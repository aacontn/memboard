"""Single write gateway for a Memboard memory folder.

Validates inputs, runs everything through the secret redactor, writes pages and `index.md` atomically
while preserving permissions, appends to `log.md`, and stores content-addressed snapshots in `history/`
so every change can be undone. Nothing is ever deleted from `history/`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Union

from . import FORMAT_VERSION, config, facts, layout, paths
from . import page as pg
from .redact import redact

LOCK_WAIT = 5.0
LOCK_STEP = 0.1
STALE_LOCK = 60.0
DEFAULT_SUMMARY_MAX = 240
UNDOABLE = ("note", "collect", "edit", "append", "replace")
HISTORY_DIR = "history"
LOG_JSONL = "log.jsonl"
OBJECTS_DIR = "objects"
LOCK_FILE = ".lock"
SNAPSHOT_FILE = "snapshot"

BUSY_MESSAGE = "Could not write: another agent is currently writing; please try again."
_HELD_LOCKS = threading.local()

_TITLE_RE = re.compile(r"^#\s+\S")
BEFORE_RE = re.compile(r"^##\s+(?:before|antes)\s*#*\s*$")
DIGEST_RE = re.compile(r"^[0-9a-f]{16}$")
_FORMAT_MARKER_RE = re.compile(r"<!--\s*memboard format(?:o)? (\d+)\s*-->")


@dataclass
class NoteResult:
    ok: bool
    message: str
    page: str = ""
    id: Optional[str] = None
    created: bool = False
    redacted: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    proposal: Optional[str] = None


@dataclass
class _Plan:
    path: Path
    before: Optional[str]
    after: str
    index: str
    title: str
    why: str
    created: bool
    redacted: List[str]
    warnings: List[str]


@dataclass
class _RevertPlan:
    entry: dict
    name: str
    path: Path
    current: Optional[str]
    restored: Optional[str]
    index: str


class BusyError(Exception):
    pass


# --- Primitives ---

def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def read_text_file(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def write_atomic(path: Path, text: str) -> None:
    """Write `path` atomically without altering existing file permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".memboard-tmp")
    tmp.write_bytes(text.encode("utf-8"))
    if path.exists():
        try:
            shutil.copymode(str(path), str(tmp))
        except OSError:
            pass
    os.replace(str(tmp), str(path))


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _summary_max_chars(memory: Path) -> int:
    try:
        limit = config.get(memory, "summary.max_chars")
    except Exception:
        return DEFAULT_SUMMARY_MAX
    return limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else DEFAULT_SUMMARY_MAX


def memory_format(memory: Path) -> int:
    """Return the format version declared in `MEMORY.md` (or `MEMORIA.md`), or `0` if unmarked."""
    try:
        text = layout.rules_path(Path(memory)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    matched = _FORMAT_MARKER_RE.search(text)
    return int(matched.group(1)) if matched else 0


def check_memory(memory: Path) -> Optional[str]:
    """Return an error message if `memory` is not a valid writable memory folder, or `None` if valid."""
    memory = Path(memory)
    if not paths.is_memory(memory):
        return "Not a memory folder: missing `MEMORY.md` in %s." % memory
    found = memory_format(memory)
    if found > FORMAT_VERSION:
        return (
            "This memory was created by a newer version of Memboard (format %d; this build supports up to %d). "
            "Nothing was written—please update Memboard on this machine." % (found, FORMAT_VERSION)
        )
    return None


def check_author_slug(author: str) -> Optional[str]:
    if not author or not author.strip():
        return "Missing author name: pass your agent slug, for example `claude-code` or `codex`."
    if not pg.valid_name(author):
        return (
            "Invalid author '%s': use lowercase ASCII letters, digits, and hyphens, "
            "for example `claude-code` or `codex`." % author
        )
    return None


@contextmanager
def lock(memory: Path, path: Optional[Path] = None) -> Iterator[None]:
    """Exclusive file lock (`history/.lock` or explicit `path`), reentrant within the same thread."""
    lock_path = Path(path) if path is not None else layout.history_lock_path(Path(memory))
    held = _HELD_LOCKS.__dict__.setdefault("paths", set())
    key = str(lock_path)
    if key in held:
        yield
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except (FileExistsError, PermissionError):
            try:
                if time.time() - lock_path.stat().st_mtime > STALE_LOCK:
                    lock_path.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise BusyError()
            time.sleep(LOCK_STEP)
    held.add(key)
    try:
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        yield
    finally:
        held.discard(key)
        try:
            lock_path.unlink()
        except OSError:
            pass


# --- History ---

def read_entries(memory: Path) -> List[dict]:
    """Read and normalize all valid entries from `history/log.jsonl` (or legacy `historial/registro.jsonl`)."""
    log_file = layout.history_log_path(Path(memory))
    if not log_file.is_file():
        return []
    out: List[dict] = []
    for line in read_text_file(log_file).splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            continue
        if not isinstance(raw, dict):
            continue
        entry = layout.normalize_history_entry(raw)
        if isinstance(entry.get("id"), str) and isinstance(entry.get("page"), str):
            out.append(entry)
    return out


def history(memory: Path, limit: int = 20, include_snapshots: bool = True) -> List[dict]:
    """Return latest history entries (newest first). Set `include_snapshots=False` to omit initial snapshots."""
    entries = [e for e in read_entries(memory) if include_snapshots or e.get("action") != "snapshot"]
    return list(reversed(entries))[:max(limit, 0)]


def new_id(memory: Path, now: datetime) -> str:
    used = {e.get("id") for e in read_entries(memory)}
    while True:
        candidate = "%s-%s" % (now.strftime("%Y%m%d-%H%M%S"), secrets.token_hex(2))
        if candidate not in used:
            return candidate


def append_history_entry(memory: Path, entry: dict) -> None:
    log_file = layout.history_log_path(Path(memory))
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(str(log_file), "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def store_object(memory: Path, text: str) -> str:
    """Save `text` into `history/objects/<digest>` if not already present, returning its 16-hex digest."""
    obj_id = digest(text)
    folder = layout.history_objects_dir(Path(memory))
    folder.mkdir(parents=True, exist_ok=True)
    obj_path = folder / obj_id
    if not obj_path.exists():
        write_atomic(obj_path, text)
    return obj_id


def read_object(memory: Path, obj_id: Optional[str]) -> Optional[str]:
    if not obj_id or not DIGEST_RE.match(str(obj_id)):
        return None
    memory = Path(memory)
    for folder in (layout.history_objects_dir(memory), memory / layout.LEGACY_HISTORY_DIR / "objetos", memory / HISTORY_DIR / OBJECTS_DIR):
        candidate = folder / str(obj_id)
        if candidate.is_file():
            return read_text_file(candidate)
    return None


def write_log_entry(memory: Path, now: datetime, action: str, title: str, line: str) -> None:
    path = layout.log_path(Path(memory))
    default_header = "# Bitácora\n" if path.name == layout.LEGACY_LOG_FILE else "# Log\n"
    prev = read_text_file(path) if path.is_file() else default_header
    entry = "## [%s] %s | %s\n%s\n" % (now.strftime("%Y-%m-%d %H:%M"), action, _one_line(title), line)
    write_atomic(path, prev.rstrip("\n") + "\n\n" + entry)


def append_log(memory: Path, action: str, title: str, line: str, now: Optional[datetime] = None) -> bool:
    """Append an entry to `log.md` under lock and after secret redaction."""
    now = now or datetime.now()
    if check_memory(memory):
        return False
    try:
        with lock(memory):
            write_log_entry(memory, now, action, redact(title)[0], redact(line)[0])
        return True
    except BusyError:
        return False


# --- Writing notes ---

def _append_to_body(body: str, extra: str) -> str:
    """Append `extra` to `body`, inserting right above `## Before` (or legacy `## Antes`) if present."""
    extra = extra.strip("\n")
    lines = body.splitlines()
    for idx, line in enumerate(pg.strip_code(body).splitlines()):
        if BEFORE_RE.match(pg.normalize(line.strip())):
            above = "\n".join(lines[:idx]).rstrip()
            below = "\n".join(lines[idx:])
            return (above + "\n\n" if above else "") + extra + "\n\n" + below
    base = body.rstrip()
    return base + "\n\n" + extra if base else extra


def redaction_notice(redacted: List[str]) -> str:
    kinds = ", ".join(sorted(set(redacted)))
    if len(redacted) == 1:
        return "Redacted 1 secret-like value (%s): credentials are never stored in memory." % kinds
    return "Redacted %d secret-like values (%s): credentials are never stored in memory." % (len(redacted), kinds)


MAX_AUTO_WHY_CHARS = 80


def _auto_why_for_replace(replace: str, with_line: Optional[str]) -> str:
    snippet = " ".join(replace.split())
    if len(snippet) > MAX_AUTO_WHY_CHARS:
        snippet = snippet[:MAX_AUTO_WHY_CHARS - 1].rstrip() + "…"
    return ("Updated: '%s'." if with_line is not None else "Retired: '%s'.") % snippet


def _page_path_for_write(memory: Path, name: str) -> Path:
    memory = Path(memory)
    for folder in (memory / layout.PAGES_DIR, memory / layout.LEGACY_PAGES_DIR):
        candidate = folder / (name + ".md")
        if candidate.is_file():
            return candidate
    return layout.pages_dir(memory) / (name + ".md")


def _all_page_files(memory: Path) -> Dict[str, Path]:
    memory = Path(memory)
    found: Dict[str, Path] = {}
    for folder in (memory / layout.LEGACY_PAGES_DIR, memory / layout.PAGES_DIR):
        if folder.is_dir():
            for p in sorted(folder.glob("*.md")):
                if p.is_file():
                    found[p.stem] = p
    return found


def _prepare(
    memory: Path,
    name: str,
    author: str,
    body: Optional[str],
    append: Optional[str],
    summary: Optional[str],
    locations: Optional[List[str]],
    section: Optional[str],
    superseded_by: Optional[str],
    why: str,
    now: datetime,
    replace: Optional[str] = None,
    with_line: Optional[str] = None,
    until: Optional[str] = None,
    preflight: bool = False,
    aliases: Optional[List[str]] = None,
) -> Union[NoteResult, _Plan]:
    memory = Path(memory)

    def fail(msg: str) -> NoteResult:
        return NoteResult(False, msg, page=name or "")

    err = check_memory(memory)
    if err:
        return fail(err)
    if not pg.valid_name(name or ""):
        return fail(
            "Invalid page name '%s': use lowercase ASCII letters, digits, and hyphens, for example `how-we-work`."
            % name
        )
    err = check_author_slug(author)
    if err:
        return fail(err)
    if body is not None and append is not None:
        return fail("Pass either the full body or text to append, not both.")
    if replace is None and (with_line is not None or until is not None):
        return fail("Missing line to replace: `--with` and `--until` require `--replace`.")
    if replace is not None:
        if body is not None or append is not None:
            return fail(
                "To update a single fact, pass only `--replace` and `--with` without a full body or `--append`."
            )
        if not replace.strip():
            return fail("Missing text for the line to replace: pass a snippet that identifies it.")
        if with_line is not None and not with_line.strip():
            return fail(
                "Replacement line is empty. To retire a fact without a replacement, omit `--with`."
            )
        until = now.strftime("%Y-%m-%d") if until is None else until
        try:
            facts.validate_date(until)
        except ValueError as date_err:
            return fail(str(date_err))
        if not (why or "").strip():
            why = _auto_why_for_replace(replace, with_line)

    path = _page_path_for_write(memory, name)
    exists = path.is_file()
    has_header_change = any(v is not None for v in (summary, locations, section, superseded_by, aliases))
    if not exists:
        if replace is not None:
            return fail("Page '%s' does not exist, so there is no fact to replace." % name)
        if append is not None:
            return fail(
                "Page '%s' does not exist, so nothing can be appended: pass a full body and a summary to create it."
                % name
            )
        if body is None:
            return fail("Page '%s' does not exist: creating it requires a body and a summary." % name)
    elif body is None and append is None and replace is None and not has_header_change:
        return fail("Nothing to note: provide a body, text to append, a fact replacement, or a header field.")

    redacted: List[str] = []
    warnings: List[str] = []

    def clean(text: str) -> str:
        scrubbed, kinds = redact(text)
        redacted.extend(kinds)
        return scrubbed

    if body is not None:
        trimmed = body.lstrip()
        _, rest = pg.split_frontmatter(trimmed)
        if trimmed.startswith("---") and rest != trimmed:
            body = rest
            warnings.append(
                "Input included YAML frontmatter; only the body was used because Memboard manages frontmatter."
            )
        body = clean(body)
    if append is not None:
        append = clean(append)
    if with_line is not None:
        with_line = clean(with_line)
    if summary is not None:
        summary = _one_line(clean(summary))
        if not summary:
            return fail(
                "A new page requires a summary: one line describing what it covers."
                if not exists
                else "Summary cannot be empty."
            )
        limit = _summary_max_chars(memory)
        if len(summary) > limit:
            return fail(
                "Summary is too long (%d characters): keep it to a single line of at most %d characters."
                % (len(summary), limit)
            )
    elif not exists:
        return fail("A new page requires a summary: one line describing what it covers.")
    why = _one_line(clean(why or ""))
    if section is not None:
        section = _one_line(clean(section)).lstrip("# ").strip()
    if locations is not None:
        locations = [loc for loc in (_one_line(clean(item)) for item in locations) if loc]
    if aliases is not None:
        aliases = [al for al in (_one_line(clean(item)) for item in aliases) if al]
        bad = [al for al in aliases if any(ch in al for ch in ",[]")]
        if bad:
            return fail(
                "An alias cannot contain commas or brackets: '%s'. Pass multiple aliases separately." % bad[0]
            )
    superseded = None
    if superseded_by is not None:
        superseded = superseded_by.strip()
        if superseded and not pg.valid_name(superseded):
            return fail(
                "`superseded_by` must be a valid page slug like `how-we-work`; got '%s'." % superseded
            )

    text_before = read_text_file(path) if exists else None
    prev_page = pg.read_text(name, text_before) if text_before is not None else None

    if body is not None:
        new_body = body
    elif append is not None and prev_page is not None:
        new_body = _append_to_body(prev_page.body, append)
    elif replace is not None and prev_page is not None and not preflight:
        try:
            new_body = facts.replace_fact(prev_page.body, replace, with_line, str(until))
        except ValueError as fact_err:
            return fail(str(fact_err))
    else:
        new_body = prev_page.body if prev_page is not None else ""

    if not exists and not any(_TITLE_RE.match(line) for line in pg.strip_code(new_body).splitlines()):
        return fail("A new page requires a `# Title` heading, for example `# How We Work`.")
    if exists and body is not None and not any(_TITLE_RE.match(line) for line in pg.strip_code(body).splitlines()):
        return fail(
            "Body for '%s' is missing a `# Title` heading and would overwrite the page with a fragment. "
            "Pass the complete page starting from `# Title`, or use `--append`." % name
        )

    fields = dict(prev_page.fields) if prev_page is not None else {}
    if summary is not None:
        fields["summary"] = summary
    fields["updated"] = now.strftime("%Y-%m-%d")
    authors = prev_page.authors if prev_page is not None else []
    if author not in authors:
        authors.append(author)
    fields["authors"] = authors
    if locations is not None:
        fields["locations"] = locations
    if aliases is not None:
        if aliases:
            fields["aliases"] = aliases
        else:
            fields.pop("aliases", None)
    if superseded is not None:
        if superseded:
            fields["superseded-by"] = superseded
        else:
            fields.pop("superseded-by", None)

    updated_page = pg.Page(name=name, fields=fields, body=new_body)
    composed = pg.compose(updated_page)

    existing_names = set(_all_page_files(memory)) | {name}
    for link in pg.links(new_body):
        if link not in existing_names:
            warnings.append("Link [[%s]] points to a page that does not exist yet." % link)
    if superseded and superseded not in existing_names:
        warnings.append("Superseding page '%s' does not exist yet." % superseded)

    index = pg.read_index(memory)
    pg.put_in_index(index, updated_page, section.strip() if section and section.strip() else None)
    return _Plan(
        path=path,
        before=text_before,
        after=composed,
        index=pg.compose_index(index),
        title=updated_page.title,
        why=why,
        created=not exists,
        redacted=redacted,
        warnings=warnings,
    )


def _no_change(plan: _Plan, name: str) -> NoteResult:
    msg = "No changes made: the page already had that content."
    if plan.redacted:
        msg += " " + redaction_notice(plan.redacted)
    return NoteResult(True, msg, page=name, redacted=plan.redacted, warnings=plan.warnings)


def _commit_note(memory: Path, name: str, author: str, requested: bool, plan: _Plan, now: datetime) -> NoteResult:
    plan.path.parent.mkdir(parents=True, exist_ok=True)
    entry_id = new_id(memory, now)
    before_id = store_object(memory, plan.before) if plan.before is not None else None
    after_id = store_object(memory, plan.after)
    write_atomic(plan.path, plan.after)
    write_atomic(layout.index_path(memory), plan.index)
    how = "requested by owner" if requested else "on its own"
    detail = plan.why or ("New page." if plan.created else "Updated page.")
    write_log_entry(memory, now, "note", plan.title, "By %s, %s. %s" % (author, how, detail))
    append_history_entry(memory, {
        "id": entry_id,
        "when": now.strftime("%Y-%m-%d %H:%M"),
        "author": author,
        "action": "note",
        "page": name,
        "title": plan.title,
        "why": plan.why,
        "before": before_id,
        "after": after_id,
        "undoes": None,
        "requested": bool(requested),
    })
    msg = ("Created new page '%s'." if plan.created else "Updated page '%s'.") % plan.title
    if plan.redacted:
        msg += " " + redaction_notice(plan.redacted)
    return NoteResult(
        True,
        msg,
        page=name,
        id=entry_id,
        created=plan.created,
        redacted=plan.redacted,
        warnings=plan.warnings,
    )


def note(
    memory: Path,
    name: str,
    author: str,
    body: Optional[str] = None,
    *,
    append: Optional[str] = None,
    summary: Optional[str] = None,
    locations: Optional[List[str]] = None,
    section: Optional[str] = None,
    superseded_by: Optional[str] = None,
    why: str = "",
    requested: bool = False,
    now: Optional[datetime] = None,
    replace: Optional[str] = None,
    with_line: Optional[str] = None,
    until: Optional[str] = None,
    aliases: Optional[List[str]] = None,
) -> NoteResult:
    """Create or update page `name` atomically with redaction, indexing, logging, and undo history."""
    memory = Path(memory)
    now = now or datetime.now()
    args = (memory, name, author, body, append, summary, locations, section, superseded_by, why, now, replace, with_line, until)
    plan = _prepare(*args, preflight=True, aliases=aliases)
    if isinstance(plan, NoteResult):
        return plan
    if replace is None and plan.after == plan.before:
        return _no_change(plan, name)
    try:
        with lock(memory):
            plan = _prepare(*args, aliases=aliases)
            if isinstance(plan, NoteResult):
                return plan
            if plan.after == plan.before:
                return _no_change(plan, name)
            return _commit_note(memory, name, author, requested, plan, now)
    except BusyError:
        return NoteResult(False, BUSY_MESSAGE, page=name)


# --- Undo ---

def _prepare_undo(memory: Path, entry_id: Optional[str], author: str) -> Union[NoteResult, _RevertPlan]:
    memory = Path(memory)
    err = check_memory(memory) or check_author_slug(author)
    if err:
        return NoteResult(False, err)
    entries = read_entries(memory)
    undone = {e.get("undoes") for e in entries if e.get("undoes")}
    if entry_id is None:
        candidates = [e for e in entries if e.get("action") in UNDOABLE and e.get("id") not in undone]
        if not candidates:
            return NoteResult(False, "Nothing to undo.")
        entry = candidates[-1]
    else:
        matched = [e for e in entries if e.get("id") == entry_id]
        if not matched:
            return NoteResult(False, "No history entry found with id %s." % entry_id)
        entry = matched[0]
        if entry.get("action") == "snapshot":
            return NoteResult(False, "Entry %s is an initial snapshot and cannot be undone." % entry_id)
        if entry.get("action") not in UNDOABLE:
            return NoteResult(False, "Entry %s is already an undo action and cannot be undone." % entry_id)
        if entry_id in undone:
            return NoteResult(False, "Entry %s has already been undone." % entry_id)

    name = str(entry.get("page") or "")
    if not pg.valid_name(name):
        return NoteResult(False, "Entry %s does not specify a valid page name." % entry.get("id"))
    path = _page_path_for_write(memory, name)
    current = read_text_file(path) if path.is_file() else None
    if (digest(current) if current is not None else None) != entry.get("after"):
        return NoteResult(
            False,
            "Page '%s' was modified after that edit: undo newer edits first." % name,
            page=name,
        )

    before_id = entry.get("before")
    index = pg.read_index(memory)
    restored = None
    if before_id is None:
        pg.remove_from_index(index, name)
    else:
        restored = read_object(memory, str(before_id))
        if restored is None:
            return NoteResult(
                False,
                "Missing historical snapshot for '%s': cannot undo." % name,
                page=name,
            )
        pg.put_in_index(index, pg.read_text(name, restored))
    return _RevertPlan(
        entry=entry,
        name=name,
        path=path,
        current=current,
        restored=restored,
        index=pg.compose_index(index),
    )


def _commit_undo(memory: Path, author: str, plan: _RevertPlan, now: datetime) -> NoteResult:
    entry = plan.entry
    if plan.current is not None:
        store_object(memory, plan.current)
    if plan.restored is None:
        if plan.path.exists():
            plan.path.unlink()
    else:
        plan.path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(plan.path, plan.restored)
    write_atomic(layout.index_path(memory), plan.index)
    title = str(entry.get("title") or plan.name)
    reverted_id = str(entry.get("id"))
    write_log_entry(
        memory,
        now,
        "undo",
        title,
        "By %s. Undoes edit %s by %s." % (author, reverted_id, entry.get("author") or "unknown"),
    )
    new_entry_id = new_id(memory, now)
    append_history_entry(memory, {
        "id": new_entry_id,
        "when": now.strftime("%Y-%m-%d %H:%M"),
        "author": author,
        "action": "undo",
        "page": plan.name,
        "title": title,
        "why": "Undoes edit %s." % reverted_id,
        "before": entry.get("after"),
        "after": entry.get("before"),
        "undoes": reverted_id,
    })
    if plan.restored is None:
        msg = (
            "Undid edit %s: removed newly created page '%s'. Its content remains in history."
            % (reverted_id, title)
        )
    else:
        msg = "Undid edit %s: restored page '%s' to its previous state." % (reverted_id, title)
    return NoteResult(True, msg, page=plan.name, id=new_entry_id)


def undo(memory: Path, entry_id: Optional[str], author: str, now: Optional[datetime] = None) -> NoteResult:
    """Undo edit `entry_id` (or the latest un-undone edit) if the page has not changed since."""
    memory = Path(memory)
    now = now or datetime.now()
    plan = _prepare_undo(memory, entry_id, author)
    if isinstance(plan, NoteResult):
        return plan
    try:
        with lock(memory):
            plan = _prepare_undo(memory, entry_id, author)
            if isinstance(plan, NoteResult):
                return plan
            return _commit_undo(memory, author, plan, now)
    except BusyError:
        return NoteResult(False, BUSY_MESSAGE)


# --- Manual edits ---

@dataclass
class ManualChange:
    page: str
    kind: str        # "edited" | "new" | "removed"


@dataclass
class _CollectedPage:
    name: str
    kind: str
    path: Path
    before: Optional[str]
    original: Optional[str]
    text: Optional[str]
    title: str
    clean: bool


@dataclass
class _CollectPlan:
    initial_snapshot: bool
    items: List[_CollectedPage]
    index: str
    redacted: List[str]
    warnings: List[str]


def known_digests(memory: Path) -> Dict[str, Optional[str]]:
    """Latest recorded `after` digest per page from history (`None` if deleted/undone)."""
    state: Dict[str, Optional[str]] = {}
    for entry in read_entries(memory):
        name = entry.get("page")
        if isinstance(name, str) and name:
            after = entry.get("after")
            state[name] = after if isinstance(after, str) else None
    return state


def has_snapshot(memory: Path) -> bool:
    """True if baseline page snapshots have been taken."""
    memory = Path(memory)
    if layout.history_snapshot_path(memory).is_file():
        return True
    return any(e.get("action") == "snapshot" for e in read_entries(memory))


def _write_initial_snapshot(memory: Path, author: str, now: datetime) -> NoteResult:
    when = now.strftime("%Y-%m-%d %H:%M")
    recorded = {e.get("page") for e in read_entries(memory)}
    snapped = 0
    for name, path in _all_page_files(memory).items():
        if name in recorded:
            continue
        text = read_text_file(path)
        append_history_entry(memory, {
            "id": new_id(memory, now),
            "when": when,
            "author": author,
            "action": "snapshot",
            "page": name,
            "title": pg.read_text(name, text).title,
            "why": "",
            "before": None,
            "after": store_object(memory, text),
            "undoes": None,
        })
        snapped += 1
    snap_marker = layout.history_snapshot_path(memory)
    snap_marker.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(snap_marker, when + "\n")
    return NoteResult(
        True,
        "Initial baseline recorded (%d pages). Future manual edits will now be detected." % snapped,
    )


def take_snapshot(memory: Path, author: str, now: Optional[datetime] = None) -> NoteResult:
    """Record baseline snapshots of all untracked pages so future manual edits can be detected."""
    memory = Path(memory)
    now = now or datetime.now()
    err = check_memory(memory) or check_author_slug(author)
    if err:
        return NoteResult(False, err)
    if has_snapshot(memory):
        return NoteResult(True, "Baseline snapshot was already recorded.")
    try:
        with lock(memory):
            if has_snapshot(memory):
                return NoteResult(True, "Baseline snapshot was already recorded.")
            return _write_initial_snapshot(memory, author, now)
    except BusyError:
        return NoteResult(False, BUSY_MESSAGE)


def manual_changes(memory: Path) -> List[ManualChange]:
    """List pages created, edited, or removed outside `guard`, sorted by slug. Read-only."""
    memory = Path(memory)
    if not has_snapshot(memory):
        return []
    known = known_digests(memory)
    current = {name: digest(read_text_file(path)) for name, path in _all_page_files(memory).items()}
    out: List[ManualChange] = []
    for name in sorted(set(known) | set(current)):
        prev = known.get(name)
        if name in current:
            if prev is None:
                out.append(ManualChange(name, "new"))
            elif prev != current[name]:
                out.append(ManualChange(name, "edited"))
        elif prev is not None:
            out.append(ManualChange(name, "removed"))
    return out


def _stored_title(memory: Path, name: str, digest_id: Optional[str]) -> str:
    raw = read_object(memory, digest_id)
    if raw is not None:
        return pg.read_text(name, raw).title
    return name


def _prepare_collect(memory: Path, author: str, now: datetime) -> Union[NoteResult, _CollectPlan]:
    memory = Path(memory)
    err = check_memory(memory) or check_author_slug(author)
    if err:
        return NoteResult(False, err)
    if not has_snapshot(memory):
        return _CollectPlan(initial_snapshot=True, items=[], index="", redacted=[], warnings=[])

    known = known_digests(memory)
    index = pg.read_index(memory)
    items: List[_CollectedPage] = []
    redacted: List[str] = []
    warnings: List[str] = []
    current_files = _all_page_files(memory)
    for item in manual_changes(memory):
        name = item.page
        path = current_files.get(name) or _page_path_for_write(memory, name)
        if not pg.valid_name(name):
            warnings.append(
                "File '%s.md' is not a valid page slug (lowercase ASCII letters, digits, hyphens): skipped." % name
            )
            continue
        before_id = known.get(name)
        if item.kind == "removed":
            pg.remove_from_index(index, name)
            items.append(_CollectedPage(
                name=name,
                kind=item.kind,
                path=path,
                before=before_id,
                original=None,
                text=None,
                title=_stored_title(memory, name, before_id),
                clean=True,
            ))
            continue

        original = read_text_file(path)
        parsed = pg.read_text(name, original)
        page_redacted: List[str] = []

        def clean(text: str) -> str:
            scrubbed, kinds = redact(text)
            page_redacted.extend(kinds)
            return scrubbed

        fields: Dict[str, pg.Value] = {}
        for key, val in parsed.fields.items():
            if key in ("updated", "authors"):
                fields[key] = val
            elif isinstance(val, list):
                fields[key] = [clean(str(v)) for v in val]
            else:
                fields[key] = clean(str(val))
        summary_val = fields.get("summary")
        if not isinstance(summary_val, str) or not summary_val.strip():
            warnings.append("Page '%s' is missing a summary." % name)
        fields["updated"] = now.strftime("%Y-%m-%d")
        authors = parsed.authors
        if author not in authors:
            authors.append(author)
        fields["authors"] = authors
        updated_page = pg.Page(name=name, fields=fields, body=clean(parsed.body))
        pg.put_in_index(index, updated_page)
        redacted.extend(page_redacted)
        items.append(_CollectedPage(
            name=name,
            kind=item.kind,
            path=path,
            before=before_id,
            original=original,
            text=pg.compose(updated_page),
            title=updated_page.title,
            clean=not page_redacted,
        ))
    return _CollectPlan(
        initial_snapshot=False,
        items=items,
        index=pg.compose_index(index),
        redacted=redacted,
        warnings=warnings,
    )


def _summarize_collected(items: List[_CollectedPage]) -> str:
    counts = [
        (sum(1 for it in items if it.kind == kind), label)
        for kind, label in (("edited", "edited manually"), ("new", "new"), ("removed", "removed"))
    ]
    parts = []
    for num, label in counts:
        if num:
            noun = "" if parts else (" page" if num == 1 else " pages")
            parts.append("%d%s %s" % (num, noun, label))
    joined = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
    return "Collected " + joined + "."


def _commit_collect(memory: Path, author: str, plan: _CollectPlan, now: datetime) -> NoteResult:
    when = now.strftime("%Y-%m-%d %H:%M")
    if plan.initial_snapshot:
        return _write_initial_snapshot(memory, author, now)
    if not plan.items:
        msg = "Nothing collected: check warnings." if plan.warnings else "No manual edits found."
        return NoteResult(True, msg, warnings=plan.warnings)

    layout.pages_dir(memory).mkdir(parents=True, exist_ok=True)
    for item in plan.items:
        if item.text is None:
            continue
        if item.clean and item.original is not None:
            store_object(memory, item.original)
        store_object(memory, item.text)
        write_atomic(item.path, item.text)
    write_atomic(layout.index_path(memory), plan.index)

    last_id = None
    for item in plan.items:
        if item.kind == "removed":
            why = "Page removed manually; previous text remains in history."
        elif item.kind == "new":
            why = "New page created manually."
        else:
            why = "Collected manual edits."
        write_log_entry(memory, now, "collect", item.title, "By %s. %s" % (author, why))
        last_id = new_id(memory, now)
        append_history_entry(memory, {
            "id": last_id,
            "when": when,
            "author": author,
            "action": "collect",
            "page": item.name,
            "title": item.title,
            "why": why,
            "before": item.before,
            "after": digest(item.text) if item.text is not None else None,
            "undoes": None,
        })
    msg = _summarize_collected(plan.items)
    if plan.redacted:
        msg += " " + redaction_notice(plan.redacted)
    return NoteResult(True, msg, id=last_id, redacted=plan.redacted, warnings=plan.warnings)


def collect(memory: Path, author: str, now: Optional[datetime] = None) -> NoteResult:
    """Collect manual page edits: redact secrets, stamp date & author, update index, log, and history."""
    memory = Path(memory)
    now = now or datetime.now()
    plan = _prepare_collect(memory, author, now)
    if isinstance(plan, NoteResult):
        return plan
    if plan.initial_snapshot:
        return take_snapshot(memory, author, now)
    if not plan.items:
        return _commit_collect(memory, author, plan, now)
    try:
        with lock(memory):
            plan = _prepare_collect(memory, author, now)
            if isinstance(plan, NoteResult):
                return plan
            return _commit_collect(memory, author, plan, now)
    except BusyError:
        return NoteResult(False, BUSY_MESSAGE)
