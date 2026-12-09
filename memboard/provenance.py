"""Line-level provenance, expiring fact scanner, and unseen agent edits tracker.

Reads the append-only change log and objects in `history/`. The only write operation is `mark_seen`,
which updates `history/seen.json` (or legacy `historial/visto.json`) under the guard lock.
"""
from __future__ import annotations

import difflib
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from . import guard, layout
from . import page as pg

MAX_VERSIONS = 200
LINE_CAP = 200

_EXPIRES_RE = re.compile(
    r"\(\s*(?:expires|until|vence|hasta)\s+(?:on\s+|el\s+)?(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4})\s*\)\s*[.,;:]?\s*$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(r"^#{1,2}\s")


@dataclass
class LineSpan:
    start_line: int
    end_line: int
    text: str
    id: str
    author: str
    when: str
    why: str
    action: str
    requested: Optional[bool]
    pre_history: bool


@dataclass(frozen=True)
class _Origin:
    id: str = ""
    author: str = ""
    when: str = ""
    why: str = ""
    action: str = ""
    requested: Optional[bool] = None
    pre_history: bool = False


_MANUAL = _Origin(action="manual")
_UNKNOWN = _Origin()
_PRE_HISTORY = _Origin(pre_history=True)


def _str(val: object) -> str:
    return val if isinstance(val, str) else ""


def _requested(entry: dict) -> Optional[bool]:
    val = entry.get("requested")
    return val if isinstance(val, bool) else None


def _origin_from(entry: dict) -> _Origin:
    action = _str(entry.get("action"))
    if action == "snapshot":
        return _Origin(
            id=_str(entry.get("id")), when=_str(entry.get("when")),
            action="snapshot", pre_history=True,
        )
    return _Origin(
        id=_str(entry.get("id")), author=_str(entry.get("author")),
        when=_str(entry.get("when")), why=_str(entry.get("why")),
        action=action, requested=_requested(entry), pre_history=False,
    )


def _body_lines(text: str) -> List[str]:
    return pg.split_frontmatter(text)[1].splitlines()


def _attribute(prev_lines: Sequence[str], origins: Sequence[_Origin], new_lines: Sequence[str],
               new_origin: _Origin) -> List[_Origin]:
    a = [ln.rstrip() for ln in prev_lines]
    b = [ln.rstrip() for ln in new_lines]
    out = [new_origin] * len(b)
    start = 0
    while start < len(a) and start < len(b) and a[start] == b[start]:
        out[start] = origins[start]
        start += 1
    end = 0
    while end < len(a) - start and end < len(b) - start and a[len(a) - 1 - end] == b[len(b) - 1 - end]:
        out[len(b) - 1 - end] = origins[len(a) - 1 - end]
        end += 1
    mid_a = a[start:len(a) - end]
    mid_b = b[start:len(b) - end]
    if mid_a and mid_b:
        matcher = difflib.SequenceMatcher(None, mid_a, mid_b, autojunk=False)
        for i, j, length in matcher.get_matching_blocks():
            for k in range(length):
                out[start + j + k] = origins[start + i + k]
    return out


def _page_chain(memory: Path, name: str) -> List[Tuple[dict, Optional[str]]]:
    chain: List[Tuple[dict, Optional[str]]] = []
    for entry in guard.read_entries(memory):
        if entry.get("page") != name:
            continue
        after = entry.get("after")
        if after is None:
            chain.append((entry, None))
            continue
        text = guard.read_object(memory, after if isinstance(after, str) else None)
        if text is not None:
            chain.append((entry, text))
    return chain


def _group_spans(lines: List[str], origins: List[_Origin]) -> List[LineSpan]:
    if not lines:
        return []
    effective = list(origins)
    prev = next((origins[i] for i, ln in enumerate(lines) if ln.strip()), origins[0])
    for i, ln in enumerate(lines):
        if ln.strip():
            prev = origins[i]
        else:
            effective[i] = prev
    out: List[LineSpan] = []
    start = 0
    for i in range(1, len(lines) + 1):
        if i == len(lines) or effective[i] != effective[start]:
            orig = effective[start]
            out.append(LineSpan(
                start_line=start + 1, end_line=i, text="\n".join(lines[start:i]),
                id=orig.id, author=orig.author, when=orig.when, why=orig.why,
                action=orig.action, requested=orig.requested, pre_history=orig.pre_history,
            ))
            start = i
    return out


def for_page(memory: Path, name: str) -> List[LineSpan]:
    """Return contiguous line spans for page `name` attributed to the history entries that wrote them."""
    if not pg.valid_name(name or ""):
        return []
    path = layout.pages_dir(memory) / (name + ".md")
    if not path.is_file():
        return []
    current_text = guard.read_text_file(path)
    today_lines = _body_lines(current_text)

    chain = _page_chain(memory, name)
    if not chain:
        base = _MANUAL if guard.has_snapshot(memory) else _PRE_HISTORY
        return _group_spans(today_lines, [base] * len(today_lines))

    by_digest: Dict[str, List[_Origin]] = {}
    prev_lines: List[str] = []
    origins: List[_Origin] = []
    if len(chain) > MAX_VERSIONS:
        chain = chain[-MAX_VERSIONS:]
        entry, txt = chain[0]
        if txt is not None:
            prev_lines = _body_lines(txt)
            origins = [_UNKNOWN] * len(prev_lines)
            by_digest[str(entry.get("after"))] = origins
        chain = chain[1:]
    else:
        first = chain[0][0]
        before = guard.read_object(memory, first.get("before")) if first.get("action") != "snapshot" else None
        if before is not None:
            prev_lines = _body_lines(before)
            origins = [_PRE_HISTORY] * len(prev_lines)
            by_digest[str(first.get("before"))] = origins

    last_digest: Optional[str] = None
    for entry, txt in chain:
        if txt is None:
            prev_lines, origins, last_digest = [], [], None
            continue
        dg = str(entry.get("after"))
        lines = _body_lines(txt)
        if dg in by_digest and len(by_digest[dg]) == len(lines):
            new_origins = list(by_digest[dg])
        else:
            new_origins = _attribute(prev_lines, origins, lines, _origin_from(entry))
            by_digest[dg] = new_origins
        prev_lines, origins, last_digest = lines, new_origins, dg

    if last_digest is None or guard.digest(current_text) != last_digest:
        origins = _attribute(prev_lines, origins, today_lines, _MANUAL)
    return _group_spans(today_lines, origins)


def page_summary(memory: Path, name: str) -> dict:
    """Return provenance spans and line counts grouped by author, unknown/pre-history, and uncollected manual edits."""
    spans = for_page(memory, name)
    by_author: Dict[str, int] = {}
    unknown = 0
    manual = 0
    for sp in spans:
        count = sum(1 for ln in sp.text.splitlines() if ln.strip())
        if sp.action == "manual":
            manual += count
        elif sp.pre_history or not sp.author:
            unknown += count
        else:
            by_author[sp.author] = by_author.get(sp.author, 0) + count
    return {
        "spans": [asdict(s) for s in spans],
        "by_author": by_author,
        "unknown_origin": unknown,
        "manual": manual,
    }


# --- Expiring facts ---

@dataclass
class Expiry:
    page: str
    line: int
    text: str
    date: str
    days: int
    expired: bool


def _parse_date(text: str) -> Optional[date]:
    parts = text.split("-")
    try:
        nums = [int(p) for p in parts]
        if len(parts[0]) == 4:
            return date(nums[0], nums[1], nums[2])
        return date(nums[2], nums[1], nums[0])
    except (ValueError, IndexError):
        return None


def _expiries_in(name: str, body: str, today: date) -> List[Expiry]:
    out: List[Expiry] = []
    raw_lines = body.splitlines()
    in_before = False
    for idx, line in enumerate(pg.strip_code(body).splitlines()):
        if _HEADING_RE.match(line):
            in_before = bool(guard.BEFORE_RE.match(pg.normalize(line.strip())))
            continue
        if in_before:
            continue
        matched = _EXPIRES_RE.search(line)
        if not matched:
            continue
        exp_date = _parse_date(matched.group(1))
        if exp_date is None:
            continue
        txt = " ".join((raw_lines[idx] if idx < len(raw_lines) else line).split())
        if len(txt) > LINE_CAP:
            txt = txt[:LINE_CAP - 1].rstrip() + "…"
        days = (exp_date - today).days
        out.append(Expiry(
            page=name, line=idx + 1, text=txt, date=exp_date.isoformat(),
            days=days, expired=days < 0,
        ))
    return out


def expiring(memory: Path, today: Optional[date] = None, warn_days: Optional[int] = 14) -> List[Expiry]:
    """Return expired facts and facts expiring within `warn_days` (`None` returns all)."""
    today = today or date.today()
    out: List[Expiry] = []
    pdir = layout.pages_dir(memory)
    if not pdir.is_dir():
        return []
    for path in sorted(pdir.glob("*.md")):
        if not path.is_file():
            continue
        body = pg.split_frontmatter(guard.read_text_file(path))[1]
        for item in _expiries_in(path.stem, body, today):
            if warn_days is None or item.days <= warn_days:
                out.append(item)
    out.sort(key=lambda e: (not e.expired, e.date, e.page, e.line))
    return out


# --- Unseen changes ---

def last_seen(memory: Path) -> Optional[dict]:
    """Return the normalized 'marked as reviewed' marker, or `None`."""
    path = layout.history_seen_path(memory)
    if not path.is_file():
        return None
    try:
        raw = json.loads(guard.read_text_file(path))
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    norm = layout.normalize_seen_dict(raw)
    return norm if isinstance(norm.get("until"), str) else None


def _after_marker(entries: List[dict], marker: Optional[dict]) -> List[dict]:
    if marker is None:
        return list(entries)
    for idx, entry in enumerate(entries):
        if entry.get("id") == marker.get("until"):
            return entries[idx + 1:]
    when = marker.get("when")
    if isinstance(when, str) and when:
        return [e for e in entries if _str(e.get("when")) > when]
    return list(entries)


def unseen(memory: Path, owner: str) -> List[dict]:
    """Return changes made after the last review marker by authors other than `owner`, newest first."""
    entries = guard.read_entries(memory)
    if not entries:
        return []
    undone = {e.get("undoes") for e in entries if isinstance(e.get("undoes"), str)}
    latest_for: Dict[str, str] = {}
    for entry in entries:
        latest_for[entry["page"]] = entry["id"]

    candidates = [
        e for e in _after_marker(entries, last_seen(memory))
        if e.get("action") != "snapshot" and e.get("author") != owner
    ]
    candidate_ids = {e["id"] for e in candidates}
    always = set()
    idx = pg.read_index(memory)
    for title, _ in idx.sections:
        if pg.is_always_read(title):
            always.update(idx.names(title))

    out: List[dict] = []
    for entry in reversed(candidates):
        if entry["id"] in undone:
            continue
        if entry.get("action") == "undo" and entry.get("undoes") in candidate_ids:
            continue
        name = entry["page"]
        out.append({
            "id": entry["id"],
            "when": _str(entry.get("when")),
            "author": _str(entry.get("author")),
            "action": _str(entry.get("action")),
            "page": name,
            "title": _str(entry.get("title")) or name,
            "why": _str(entry.get("why")),
            "requested": _requested(entry),
            "new": entry.get("before") is None,
            "undoable": latest_for.get(name) == entry["id"] and entry.get("action") in guard.UNDOABLE,
            "always_read": name in always,
        })
    return out


def mark_seen(memory: Path, author: str, now: Optional[datetime] = None) -> Tuple[bool, str]:
    """Record the latest reviewed history entry ID in `history/seen.json` under lock."""
    now = now or datetime.now()
    err = guard.check_memory(memory)
    if err:
        return False, err
    author = " ".join((author or "").split())
    if not author:
        return False, "Missing reviewer name: pass the owner slug."
    try:
        with guard.lock(memory):
            entries = guard.read_entries(memory)
            if not entries:
                return False, "No changes in history yet; nothing to mark as reviewed."
            marker = {"until": entries[-1]["id"], "when": now.strftime("%Y-%m-%d %H:%M"), "author": author}
            guard.write_atomic(
                layout.history_seen_path(memory),
                json.dumps(marker, ensure_ascii=False, indent=2) + "\n",
            )
    except guard.BusyError:
        return False, "Could not mark reviewed: another agent is writing; try again."
    return True, "Marked changes as reviewed up to %s." % now.strftime("%H:%M")
