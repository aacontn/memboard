"""Disposable per-host SQLite (FTS5 + trigram + optional vector) search index.

Stored outside the memory folder under `<config_dir>/indices/<path-digest>.sqlite` so it never syncs across
machines and can always be rebuilt from Markdown pages on disk. Never makes network calls on its own; only runs
the user's configured `search.command` (without a shell, with a timeout) if set.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import time
from array import array
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from . import config, layout, paths
from . import page as pg
from . import search as _search

VERSION = "3"
DIR_NAME = "indices"
LOCK_TIMEOUT = 5.0
WEIGHTS = (10.0, 10.0, 10.0, 5.0, 2.0, 1.0, 0.5)
CURRENT_COLS = "{name title aliases summary locations body}"
LINK_BOOST = 0.1
LINK_BOOST_CAP = 3
CANDIDATE_CAP = 500
MIN_SIMILARITY = 0.3
TRIGRAM_CAP = 300
RRF_K = 60
BATCH_SIZE = 32
MAX_VECTORS_PER_RUN = 512
MAX_COSINE_PAGES = 5000
VECTOR_TEXT_CAP = 2000
BATCH_TIMEOUT = 120
VECTOR_TIME_BUDGET = 60
QUERY_TIMEOUT = 30
FAILURE_COOLDOWN = 600
MAX_DIMENSIONS = 8192

_TABLES = ("meta", "pages", "text_idx", "trigrams", "vectors")
_SEP_RE = re.compile(r"[\W_]+")


class NoIndex(Exception):
    """Usable index unavailable; callers fall back to scanning Markdown pages directly."""


class Busy(NoIndex):
    """Another process currently holds the SQLite write lock."""


@dataclass
class Hit:
    name: str
    score: float
    title: str = ""
    summary: str = ""
    via: List[str] = field(default_factory=list)   # "words", "similar", "semantic"
    current: bool = True


# --- File locations ---

def index_db_path(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> Path:
    home, env = config._env(home, env)
    real = str(Path(memory).expanduser().resolve())
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:16]
    return paths.config_dir(home, env) / DIR_NAME / (digest + ".sqlite")


def _sidecars(path: Path) -> List[Path]:
    return [path] + [path.with_name(path.name + ext) for ext in ("-journal", "-wal", "-shm")]


def _remove_files(path: Path) -> bool:
    existed = False
    for f in _sidecars(path):
        try:
            f.unlink()
            existed = True
        except FileNotFoundError:
            pass
    return existed


# --- Connection & schema ---

def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(path), timeout=LOCK_TIMEOUT, isolation_level=None)


def _is_busy(err: BaseException) -> bool:
    msg = str(err).lower()
    return isinstance(err, sqlite3.OperationalError) and ("locked" in msg or "busy" in msg)


@contextmanager
def _tx(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    conn.execute("COMMIT")


def _meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def _schema_version(conn: sqlite3.Connection) -> Optional[str]:
    row = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone()
    return _meta(conn, "version") if row else None


def _create_schema(conn: sqlite3.Connection, memory: Path) -> None:
    for table in _TABLES:
        conn.execute("DROP TABLE IF EXISTS %s" % table)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE pages (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, size INTEGER NOT NULL, "
        "mtime INTEGER NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL, links TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE VIRTUAL TABLE text_idx USING fts5(name, title, aliases, summary, locations, body, before_text, "
        "tokenize = 'unicode61 remove_diacritics 2')"
    )
    conn.execute(
        "CREATE TABLE vectors (id INTEGER PRIMARY KEY, mtime INTEGER NOT NULL, vector BLOB NOT NULL, norm REAL NOT NULL)"
    )
    try:
        conn.execute("CREATE VIRTUAL TABLE trigrams USING fts5(text, tokenize = 'trigram')")
        has_trigrams = "1"
    except sqlite3.OperationalError as err:
        if _is_busy(err):
            raise
        has_trigrams = "0"
    _set_meta(conn, "trigrams", has_trigrams)
    _set_meta(conn, "memory", str(Path(memory).resolve()))
    _set_meta(conn, "version", VERSION)


def _prepare(conn: sqlite3.Connection, memory: Path) -> None:
    if _schema_version(conn) == VERSION:
        return
    with _tx(conn):
        if _schema_version(conn) != VERSION:
            _create_schema(conn, memory)


# --- Indexing ---

def _str_val(val: pg.Value) -> str:
    if isinstance(val, list):
        return ", ".join(str(v) for v in val)
    return str(val or "")


def _on_disk(memory: Path) -> Dict[str, Tuple[Path, int, int]]:
    folder = layout.pages_dir(memory)
    out: Dict[str, Tuple[Path, int, int]] = {}
    if not folder.is_dir():
        return out
    for path in folder.glob("*.md"):
        try:
            if not path.is_file():
                continue
            st = path.stat()
        except OSError:
            continue
        out[path.stem] = (path, st.st_size, st.st_mtime_ns)
    return out


def _delete_page(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT id FROM pages WHERE name = ?", (name,)).fetchone()
    if not row:
        return False
    conn.execute("DELETE FROM text_idx WHERE rowid = ?", (row[0],))
    if _meta(conn, "trigrams") == "1":
        conn.execute("DELETE FROM trigrams WHERE rowid = ?", (row[0],))
    conn.execute("DELETE FROM vectors WHERE id = ?", (row[0],))
    conn.execute("DELETE FROM pages WHERE id = ?", (row[0],))
    return True


def _store_page(conn: sqlite3.Connection, name: str, page: pg.Page, size: int, mtime: int,
                with_trigrams: bool) -> None:
    title = page.title
    summary = _str_val(page.summary)
    locations = "\n".join(str(loc) for loc in page.locations)
    aliases = "\n".join(pg.aliases_of(page))
    page_links = [lnk for lnk in pg.links(page.body) if lnk != name]
    row_data = (size, mtime, title, summary, json.dumps(page_links, ensure_ascii=False))
    existing = conn.execute("SELECT id FROM pages WHERE name = ?", (name,)).fetchone()
    if existing:
        pid = existing[0]
        conn.execute(
            "UPDATE pages SET size = ?, mtime = ?, title = ?, summary = ?, links = ? WHERE id = ?",
            row_data + (pid,),
        )
        conn.execute("DELETE FROM text_idx WHERE rowid = ?", (pid,))
        if with_trigrams:
            conn.execute("DELETE FROM trigrams WHERE rowid = ?", (pid,))
        conn.execute("DELETE FROM vectors WHERE id = ?", (pid,))
    else:
        cur = conn.execute(
            "INSERT INTO pages (name, size, mtime, title, summary, links) VALUES (?, ?, ?, ?, ?, ?)",
            (name,) + row_data,
        )
        pid = cur.lastrowid
    body, before_text = _search.split_before(page.body)
    conn.execute(
        "INSERT INTO text_idx (rowid, name, title, aliases, summary, locations, body, before_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (pid, name.replace("-", " "), title, aliases, summary, locations, body, before_text),
    )
    if with_trigrams:
        flat = pg.normalize(" ".join((name.replace("-", " "), title, aliases, summary)))
        conn.execute("INSERT INTO trigrams (rowid, text) VALUES (?, ?)", (pid, flat))


def _update_db(db_path: Path, memory: Path, cmd: str) -> Dict[str, int]:
    conn = _connect(db_path)
    try:
        _prepare(conn, memory)
        stored = {name: (size, mtime) for name, size, mtime in conn.execute("SELECT name, size, mtime FROM pages")}
        disk = _on_disk(memory)
        changed = [n for n, (_, sz, mt) in sorted(disk.items()) if stored.get(n) != (sz, mt)]
        removed = sorted(n for n in stored if n not in disk)
        indexed = removed_count = 0
        if changed or removed:
            loaded: List[Tuple[str, pg.Page, int, int]] = []
            for name in changed:
                fpath, sz, mt = disk[name]
                try:
                    loaded.append((name, pg.read(fpath), sz, mt))
                except OSError:
                    continue
            with _tx(conn):
                with_trigrams = _meta(conn, "trigrams") == "1"
                for name in removed:
                    removed_count += 1 if _delete_page(conn, name) else 0
                for name, page, sz, mt in loaded:
                    _store_page(conn, name, page, sz, mt, with_trigrams)
                    indexed += 1
                _set_meta(conn, "updated_at", datetime.now().isoformat(timespec="seconds"))
        total = conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
        vectors = _update_vectors(conn, memory, cmd, total) if cmd else 0
        return {"indexed": indexed, "removed": removed_count, "pages": total, "vectors": vectors}
    finally:
        conn.close()


def refresh(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> Dict[str, int]:
    """Incrementally update the index for `memory`, creating or rebuilding it if needed."""
    memory = Path(memory)
    db_path = index_db_path(memory, home, env)
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as err:
        raise NoIndex("Could not create search index directory.") from err
    cmd = _search_command(memory, home, env)
    for attempt in (1, 2):
        try:
            return _update_db(db_path, memory, cmd)
        except sqlite3.Error as err:
            if _is_busy(err):
                raise Busy("Another process is updating the search index.") from err
            if attempt == 2:
                raise NoIndex("Could not rebuild the search index.") from err
            try:
                _remove_files(db_path)
            except OSError as rem_err:
                raise NoIndex("Search index is corrupted and could not be removed.") from rem_err
    raise NoIndex("Could not rebuild the search index.")


# --- Vector embeddings helper ---

def _search_command(memory: Path, home: Optional[Path], env: Optional[Dict[str, str]]) -> str:
    try:
        val = config.get(memory, "search.command", home, env)
    except Exception:
        return ""
    return val.strip() if isinstance(val, str) else ""


def _split_cmd(cmd: str) -> List[str]:
    if os.name != "nt":
        return shlex.split(cmd)
    parts = shlex.split(cmd, posix=False)
    return [p[1:-1] if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]


def _valid_vector(vec) -> bool:
    if not isinstance(vec, list) or not vec or len(vec) > MAX_DIMENSIONS:
        return False
    for num in vec:
        if isinstance(num, bool) or not isinstance(num, (int, float)):
            return False
        if not math.isfinite(num) or abs(num) > 1e30:
            return False
    return True


def _request_vectors(cmd: str, folder: Path, texts: Sequence[Tuple[str, str]], timeout: int) -> Dict[str, List[float]]:
    try:
        argv = _split_cmd(cmd)
    except ValueError:
        return {}
    if not argv or not texts:
        return {}
    stdin_data = "".join(json.dumps({"id": key, "text": txt}, ensure_ascii=False) + "\n" for key, txt in texts)
    try:
        proc = subprocess.run(
            argv, input=stdin_data, cwd=str(folder), timeout=timeout, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, universal_newlines=True, encoding="utf-8", errors="replace",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    requested = {k for k, _ in texts}
    out: Dict[str, List[float]] = {}
    for line in (proc.stdout or "").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        rec_id, vec = rec.get("id"), rec.get("vector")
        if isinstance(rec_id, str) and rec_id in requested and _valid_vector(vec):
            out[rec_id] = [float(x) for x in vec]
    return out


def _to_blob(vec: List[float]) -> Tuple[bytes, float]:
    arr = array("f", vec)
    return arr.tobytes(), math.sqrt(sum(x * x for x in arr))


def _from_blob(blob: bytes) -> array:
    arr = array("f")
    arr.frombytes(blob)
    return arr


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _recent_failure(conn: sqlite3.Connection) -> bool:
    try:
        return float(_meta(conn, "vectors_failed") or 0) > time.time() - FAILURE_COOLDOWN
    except ValueError:
        return False


def _vector_text(title: str, aliases: str, summary: str, body: str) -> str:
    alt = " · ".join(a for a in (aliases or "").splitlines() if a.strip())
    return "\n".join((title or "", alt, summary or "", (body or "")[:VECTOR_TEXT_CAP]))


def _update_vectors(conn: sqlite3.Connection, memory: Path, cmd: str, total: int) -> int:
    if total > MAX_COSINE_PAGES:
        return 0
    cmd_hash = _digest(cmd)
    try:
        if _meta(conn, "vectors_cmd") != cmd_hash:
            with _tx(conn):
                conn.execute("DELETE FROM vectors")
                conn.execute("DELETE FROM meta WHERE key = 'vectors_failed'")
                _set_meta(conn, "vectors_cmd", cmd_hash)
        if _recent_failure(conn):
            return 0
    except sqlite3.OperationalError as err:
        if _is_busy(err):
            return 0
        raise
    missing = conn.execute(
        "SELECT p.id, p.name, p.mtime FROM pages p LEFT JOIN vectors v ON v.id = p.id AND v.mtime = p.mtime "
        "WHERE v.id IS NULL ORDER BY p.name LIMIT ?",
        (MAX_VECTORS_PER_RUN,),
    ).fetchall()
    done = 0
    deadline = time.monotonic() + VECTOR_TIME_BUDGET
    for offset in range(0, len(missing), BATCH_SIZE):
        if offset and time.monotonic() > deadline:
            break
        batch = missing[offset:offset + BATCH_SIZE]
        texts = []
        for pid, name, _ in batch:
            row = conn.execute(
                "SELECT title, aliases, summary, body FROM text_idx WHERE rowid = ?", (pid,)
            ).fetchone()
            if row:
                texts.append((name, _vector_text(*row)))
        vectors = _request_vectors(cmd, memory, texts, BATCH_TIMEOUT)
        try:
            if not vectors:
                with _tx(conn):
                    _set_meta(conn, "vectors_failed", str(time.time()))
                break
            with _tx(conn):
                for pid, name, mt in batch:
                    if name not in vectors:
                        continue
                    blob, norm = _to_blob(vectors[name])
                    conn.execute(
                        "INSERT OR REPLACE INTO vectors (id, mtime, vector, norm) SELECT ?, ?, ?, ? "
                        "WHERE EXISTS (SELECT 1 FROM pages WHERE id = ? AND mtime = ?)",
                        (pid, mt, blob, norm, pid, mt),
                    )
                    done += 1
        except sqlite3.OperationalError as err:
            if _is_busy(err):
                break
            raise
    return done


# --- Querying ---

def _data_by_id(conn: sqlite3.Connection, ids: List[int]) -> Dict[int, Tuple[str, List[str]]]:
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    out: Dict[int, Tuple[str, List[str]]] = {}
    for pid, name, raw_links in conn.execute(
        "SELECT id, name, links FROM pages WHERE id IN (%s)" % placeholders, ids
    ):
        try:
            parsed = json.loads(raw_links)
        except ValueError:
            parsed = []
        out[pid] = (name, [str(lnk) for lnk in parsed] if isinstance(parsed, list) else [])
    return out


def _match_expr(words: List[str], joiner: str) -> str:
    return joiner.join('"%s" *' % w.replace('"', '""') for w in words)


def _before_only(conn: sqlite3.Connection, words: List[str], hits: List[Tuple[str, float]]) -> set:
    if not hits:
        return set()
    expr = "%s : (%s)" % (CURRENT_COLS, _match_expr(words, " OR "))
    current_names = {
        name for (name,) in conn.execute(
            "SELECT p.name FROM text_idx JOIN pages p ON p.id = text_idx.rowid WHERE text_idx MATCH ?", (expr,)
        )
    }
    return {name for name, _ in hits if name not in current_names}


def _by_words(conn: sqlite3.Connection, words: List[str], joiner: str, cap: int) -> List[Tuple[str, float]]:
    w_str = ", ".join(repr(w) for w in WEIGHTS)
    rows = conn.execute(
        "SELECT rowid, bm25(text_idx, %s) AS rank FROM text_idx WHERE text_idx MATCH ? ORDER BY rank LIMIT ?" % w_str,
        (_match_expr(words, joiner), cap),
    ).fetchall()
    data = _data_by_id(conn, [r[0] for r in rows])
    found = {data[pid][0] for pid, _ in rows if pid in data}
    incoming: Counter = Counter()
    for pid, _ in rows:
        if pid not in data:
            continue
        name, out_links = data[pid]
        for dst in set(out_links):
            if dst != name and dst in found:
                incoming[dst] += 1
    out: List[Tuple[str, float]] = []
    for pid, rank in rows:
        if pid not in data:
            continue
        name = data[pid][0]
        out.append((name, -float(rank) * (1 + LINK_BOOST * min(incoming[name], LINK_BOOST_CAP))))
    out.sort(key=lambda pair: (-pair[1], pair[0]))
    return out


def _trigrams(word: str) -> set:
    return {word[i:i + 3] for i in range(len(word) - 2)}


def _by_trigrams(conn: sqlite3.Connection, words: List[str], cap: int) -> List[Tuple[str, float]]:
    wanted = [(w, _trigrams(w)) for w in words if len(w) >= 3]
    all_tris = sorted(set().union(*[t for _, t in wanted])) if wanted else []
    if not all_tris:
        return []
    expr = " OR ".join('"%s"' % t.replace('"', '""') for t in all_tris)
    rows = conn.execute(
        "SELECT rowid, text FROM trigrams WHERE trigrams MATCH ? ORDER BY rank LIMIT ?",
        (expr, TRIGRAM_CAP),
    ).fetchall()
    scores: Dict[int, float] = {}
    for pid, txt in rows:
        own_tris = [_trigrams(w) for w in set(_SEP_RE.split(txt or "")) if len(w) >= 3]
        score = 0.0
        for _, tri in wanted:
            best = max((len(tri & other) / float(len(tri | other)) for other in own_tris), default=0.0)
            if best >= MIN_SIMILARITY:
                score += best
        if score:
            scores[pid] = score
    data = _data_by_id(conn, list(scores))
    out = [(data[pid][0], sc) for pid, sc in scores.items() if pid in data]
    out.sort(key=lambda pair: (-pair[1], pair[0]))
    return out[:cap]


def _by_semantics(conn: sqlite3.Connection, memory: Path, query_text: str, cmd: str,
                  cap: int) -> List[Tuple[str, float]]:
    if _meta(conn, "vectors_cmd") != _digest(cmd) or _recent_failure(conn):
        return []
    page_count = conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
    if page_count > MAX_COSINE_PAGES:
        return []
    if not conn.execute("SELECT 1 FROM vectors LIMIT 1").fetchone():
        return []
    qvec = _request_vectors(cmd, memory, [("query", query_text)], QUERY_TIMEOUT).get("query")
    if not qvec:
        return []
    qnorm = math.sqrt(sum(x * x for x in qvec))
    if not qnorm:
        return []
    out: List[Tuple[str, float]] = []
    for name, blob, norm in conn.execute(
        "SELECT p.name, v.vector, v.norm FROM vectors v JOIN pages p ON p.id = v.id AND p.mtime = v.mtime"
    ):
        if not norm:
            continue
        pvec = _from_blob(blob)
        if len(pvec) != len(qvec):
            continue
        cos = sum(a * b for a, b in zip(qvec, pvec)) / (qnorm * norm)
        if cos > 0:
            out.append((name, cos))
    out.sort(key=lambda pair: (-pair[1], pair[0]))
    return out[:cap]


def _rrf_fuse(lists: List[List[Tuple[str, float]]]) -> List[Tuple[str, float]]:
    scores: Dict[str, float] = {}
    for ranked in lists:
        for rank, (name, _) in enumerate(ranked, 1):
            scores[name] = scores.get(name, 0.0) + 1.0 / (RRF_K + rank)
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))


def _run_query(conn: sqlite3.Connection, memory: Path, query_text: str, words: List[str], limit: int,
               cmd: str) -> List[Hit]:
    cap = min(max(limit * 5, 50), CANDIDATE_CAP)
    lexical = _by_words(conn, words, " AND ", cap)
    if not lexical and len(words) > 1:
        lexical = _by_words(conn, words, " OR ", cap)
    via_mode = "words"
    old_only = _before_only(conn, words, lexical)
    if not lexical and _meta(conn, "trigrams") == "1":
        lexical, via_mode = _by_trigrams(conn, words, cap), "similar"
    lexical = [p for p in lexical if p[0] not in old_only] + [p for p in lexical if p[0] in old_only]
    semantic = _by_semantics(conn, memory, query_text, cmd, cap) if cmd else []
    via: Dict[str, List[str]] = {}
    for name, _ in lexical:
        via.setdefault(name, []).append(via_mode)
    for name, _ in semantic:
        via.setdefault(name, []).append("semantic")
    ordered = _rrf_fuse([lexical, semantic]) if semantic else lexical
    ordered = [p for p in ordered if p[0] not in old_only] + [p for p in ordered if p[0] in old_only]
    ordered = ordered[:limit]
    if not ordered:
        return []
    placeholders = ", ".join("?" for _ in ordered)
    info = {
        name: (title, summary) for name, title, summary in conn.execute(
            "SELECT name, title, summary FROM pages WHERE name IN (%s)" % placeholders,
            [n for n, _ in ordered],
        )
    }
    return [
        Hit(
            name=name, score=score, title=info.get(name, ("", ""))[0], summary=info.get(name, ("", ""))[1],
            via=via.get(name, []), current=name not in old_only,
        )
        for name, score in ordered
    ]


def query(memory: Path, text: str, limit: int = 10, home: Optional[Path] = None,
          env: Optional[Dict[str, str]] = None) -> List[Hit]:
    """Query the existing SQLite index for `text` without updating it first."""
    words = _search.query_words(text)
    if not words or limit <= 0:
        return []
    memory = Path(memory)
    db_path = index_db_path(memory, home, env)
    if not db_path.is_file():
        raise NoIndex("Search index does not exist yet.")
    cmd = _search_command(memory, home, env)
    try:
        conn = _connect(db_path)
        try:
            if _schema_version(conn) != VERSION:
                raise NoIndex("Search index belongs to a different schema version.")
            return _run_query(conn, memory, text, words, limit, cmd)
        finally:
            conn.close()
    except sqlite3.Error as err:
        if _is_busy(err):
            raise Busy("Another process holds the search index lock.") from err
        raise NoIndex("Could not read the search index.") from err


# --- Clear & status ---

def clear(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> bool:
    """Remove the search index files for `memory` on this machine. Leaves the memory intact."""
    return _remove_files(index_db_path(memory, home, env))


def status(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> Dict:
    """Return index metadata: `path`, `exists`, `pages`, `bytes`, `vectors`, `updated_at`, `corrupt`."""
    db_path = index_db_path(memory, home, env)
    out: Dict = {
        "path": str(db_path),
        "exists": db_path.is_file(),
        "pages": 0,
        "bytes": 0,
        "vectors": False,
        "updated_at": None,
        "corrupt": False,
    }
    if not out["exists"]:
        return out
    for f in _sidecars(db_path):
        try:
            out["bytes"] += f.stat().st_size
        except OSError:
            pass
    try:
        conn = _connect(db_path)
        try:
            if _schema_version(conn) != VERSION:
                out["corrupt"] = True
                return out
            out["pages"] = conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
            out["vectors"] = conn.execute("SELECT 1 FROM vectors LIMIT 1").fetchone() is not None
            out["updated_at"] = _meta(conn, "updated_at")
        finally:
            conn.close()
    except sqlite3.Error:
        out["corrupt"] = True
    return out
