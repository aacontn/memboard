"""Temporal point-in-time queries across history snapshots and `## Before` sections.

Answers what a page said on a given date (`as_of`), what facts ceased to be current (`timeline`), and
what pages said about query terms on a past date (`search_as_of`), comparing against today. Read-only.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import guard, layout
from . import page as pg
from . import search as _search

LINE_CAP = 200


@dataclass
class Snapshot:
    """State of a page at the end of a target day."""
    text: str
    when: str
    author: str
    existed: bool
    id: str = ""
    pre_history: bool = False


@dataclass
class TimelineSpan:
    """A retired fact recorded under `## Before` / `## Antes`."""
    text: str
    until: Optional[str]
    since: Optional[str]
    line: str


@dataclass
class HistoricalHit:
    """What a page stated on a historical date that matches a query."""
    page: str
    title: str
    line: str
    when: str
    author: str
    pre_history: bool
    still_true: bool
    today_note: str = ""
    score: int = 0


def _entry_date(entry: dict) -> Optional[date]:
    when = entry.get("when")
    if not isinstance(when, str) or len(when) < 10:
        return None
    try:
        return date.fromisoformat(when[:10])
    except ValueError:
        return None


def _by_page(memory: Path) -> Dict[str, List[dict]]:
    out: Dict[str, List[dict]] = {}
    for entry in guard.read_entries(memory):
        name = entry.get("page")
        if isinstance(name, str) and name and _entry_date(entry) is not None:
            out.setdefault(name, []).append(entry)
    return out


def _str(val: object) -> str:
    return val if isinstance(val, str) else ""


def _snapshot_from(memory: Path, entry: dict) -> Optional[Snapshot]:
    when = _str(entry.get("when"))
    is_snap = entry.get("action") == "snapshot"
    author = "" if is_snap else _str(entry.get("author"))
    after = entry.get("after")
    if after is None:
        return Snapshot(text="", when=when, author=author, existed=False, id=_str(entry.get("id")))
    text = guard.read_object(memory, after if isinstance(after, str) else None)
    if text is None:
        return None
    return Snapshot(
        text=text, when=when, author=author, existed=True,
        id=_str(entry.get("id")), pre_history=is_snap,
    )


def _before_log(memory: Path, first: dict) -> Optional[Snapshot]:
    if first.get("action") == "snapshot":
        return _snapshot_from(memory, first)
    text = guard.read_object(memory, first.get("before") if isinstance(first.get("before"), str) else None)
    if text is None:
        return None
    return Snapshot(text=text, when="", author="", existed=True, pre_history=True)


def _on_date(memory: Path, entries: List[dict], target_date: date) -> Optional[Snapshot]:
    up_to = [e for e in entries if (_entry_date(e) or date.max) <= target_date]
    if up_to:
        return _snapshot_from(memory, up_to[-1])
    if entries:
        return _before_log(memory, entries[0])
    return None


def as_of(memory: Path, name: str, target_date: date) -> Optional[Snapshot]:
    """Return how page `name` looked at the end of `target_date`, or `None` if unavailable."""
    memory = Path(memory)
    if not pg.valid_name(name or ""):
        return None
    return _on_date(memory, _by_page(memory).get(name, []), target_date)


# --- Timeline ---

def _norm_key(text: str) -> str:
    return " ".join(pg.normalize(text or "").split())


def _versions(memory: Path, entries: List[dict]) -> List[Tuple[Optional[str], bool, Optional[str]]]:
    out: List[Tuple[Optional[str], bool, Optional[str]]] = []
    if not entries:
        return out
    prev = _before_log(memory, entries[0])
    if prev is not None and entries[0].get("action") != "snapshot":
        out.append((None, True, pg.split_frontmatter(prev.text)[1]))
    for entry in entries:
        snap = _snapshot_from(memory, entry)
        if snap is None:
            continue
        d = _entry_date(entry)
        day = d.isoformat() if d else None
        out.append((day, snap.pre_history, pg.split_frontmatter(snap.text)[1] if snap.existed else None))
    return out


def _since_dates(versions: List[Tuple[Optional[str], bool, Optional[str]]]) -> Dict[Tuple[Optional[str], str], Optional[str]]:
    active_since: Dict[str, Optional[str]] = {}
    in_before: Set[Tuple[Optional[str], str]] = set()
    out: Dict[Tuple[Optional[str], str], Optional[str]] = {}
    for day, pre_history, body in versions:
        if body is None:
            active_since, in_before = {}, set()
            continue
        lines = _search.parse_lines(body)
        now_since: Dict[str, Optional[str]] = {}
        now_before: Set[Tuple[Optional[str], str]] = set()
        for ln in lines:
            key = _norm_key(ln.content)
            if ln.in_before:
                pair = (ln.until, key)
                now_before.add(pair)
                if pair not in in_before:
                    since = active_since.get(key)
                    if since is not None or pair not in out:
                        out[pair] = since
            elif key not in now_since:
                now_since[key] = active_since[key] if key in active_since else (None if pre_history else day)
        active_since, in_before = now_since, now_before
    return out


def timeline(memory: Path, name: str) -> List[TimelineSpan]:
    """Return facts from `## Before`/`## Antes` for page `name`, newest first."""
    memory = Path(memory)
    if not pg.valid_name(name or ""):
        return []
    entries = _by_page(memory).get(name, [])
    path = layout.pages_dir(memory) / (name + ".md")
    if path.is_file():
        body = pg.split_frontmatter(guard.read_text_file(path))[1]
    else:
        last = _snapshot_from(memory, entries[-1]) if entries else None
        if last is None or not last.existed:
            return []
        body = pg.split_frontmatter(last.text)[1]
    sinces = _since_dates(_versions(memory, entries))
    spans = [
        TimelineSpan(
            text=ln.content, until=ln.until, since=sinces.get((ln.until, _norm_key(ln.content))),
            line=ln.text.strip(),
        )
        for ln in _search.parse_lines(body) if ln.in_before
    ]
    spans.sort(key=lambda sp: sp.until or "", reverse=True)
    return spans


# --- Historical search ---

def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= LINE_CAP else text[:LINE_CAP - 1].rstrip() + "…"


def _today_status(memory: Path, name: str, line: Optional[_search.BodyLine], summary: str,
                  today: date) -> Tuple[bool, str]:
    path = layout.pages_dir(memory) / (name + ".md")
    if not path.is_file():
        return False, "page was removed"
    current = pg.read(path)
    if line is None:
        if _norm_key(current.summary) == _norm_key(summary):
            return True, ""
        return False, "summary now says '%s'" % _clip(current.summary)
    key = _norm_key(line.content)
    today_lines = _search.parse_lines(current.body)
    if any(not ln.in_before and _norm_key(ln.content) == key and ln.is_current(today) for ln in today_lines):
        return True, ""
    for ln in today_lines:
        if ln.in_before and _norm_key(ln.content) == key:
            return False, ("moved to Before until %s" % ln.until) if ln.until else "moved to Before"
    for ln in today_lines:
        if not ln.in_before and _norm_key(ln.content) == key and ln.expires:
            return False, "expired on %s" % ln.expires.isoformat()
    return False, "removed"


def search_as_of(memory: Path, query: str, target_date: date, limit: int = 5,
                 today: Optional[date] = None) -> List[HistoricalHit]:
    """Search pages as they stood at the end of `target_date` and note whether each fact still holds today."""
    memory = Path(memory)
    today = today or date.today()
    terms = _search.query_words(query)
    if not terms or limit <= 0:
        return []
    out: List[Tuple[int, int, HistoricalHit]] = []
    for name, entries in sorted(_by_page(memory).items()):
        snap = _on_date(memory, entries, target_date)
        if snap is None or not snap.existed:
            continue
        page = pg.read_text(name, snap.text)
        head = (
            _search._words(name.replace("-", " "))
            + _search._words(page.title)
            + [w for a in pg.aliases_of(page) for w in _search._words(a)]
            + _search._words(page.summary)
        )
        matched = {t for t in terms if _search._matches(t, head)}
        best: Optional[_search.BodyLine] = None
        best_count = 0
        for ln in _search.parse_lines(page.body):
            if not ln.is_current(target_date):
                continue
            words = _search._words(ln.text)
            here = [t for t in terms if _search._matches(t, words)]
            matched.update(here)
            if len(here) > best_count and not ln.text.lstrip().startswith("#"):
                best, best_count = ln, len(here)
        if not matched:
            continue
        still_true, today_note = _today_status(memory, name, best, page.summary, today)
        hit = HistoricalHit(
            page=name, title=page.title, line=_clip(best.text if best else page.summary),
            when=snap.when, author=snap.author, pre_history=snap.pre_history,
            still_true=still_true, today_note=today_note, score=len(matched) * 10 + best_count,
        )
        out.append((len(matched), best_count, hit))
    out.sort(key=lambda t: (-t[0], -t[1], t[2].page))
    return [h for _, _, h in out[:limit]]


# --- Formatting ---

def _since_phrase(when: str, author: str, pre_history: bool) -> str:
    if pre_history:
        return "already present before history tracking started"
    if author:
        return "as of %s by %s" % (when, author)
    return "as of %s" % when


def format_as_of(name: str, target_date: date, snap: Optional[Snapshot]) -> str:
    day = target_date.isoformat()
    if snap is None:
        return "No record of '%s' on or before %s (did not exist or predates history)." % (name, day)
    if not snap.existed:
        return "On %s page '%s' did not exist (removed on %s)." % (day, name, snap.when)
    page = pg.read_text(name, snap.text)
    body = page.body.strip("\n")
    return "Page '%s' on %s (%s):\n\n%s" % (
        page.title, day, _since_phrase(snap.when, snap.author, snap.pre_history), body
    )


def format_timeline(name: str, spans: List[TimelineSpan]) -> str:
    if not spans:
        return "No retired facts found in '%s'." % name
    lines = ["Retired facts in '%s' (newest first):" % name]
    for sp in spans:
        if sp.since and sp.until:
            span = "from %s to %s" % (sp.since, sp.until)
        elif sp.until:
            span = "until %s" % sp.until
        elif sp.since:
            span = "since %s" % sp.since
        else:
            span = "undated"
        lines.append("- %s: %s" % (span, _clip(sp.text)))
    return "\n".join(lines)


def format_search_as_of(query: str, target_date: date, hits: List[HistoricalHit]) -> str:
    day = target_date.isoformat()
    if not hits:
        return "No pages mentioned '%s' on %s." % (query, day)

    def block(h: HistoricalHit) -> str:
        text = "%s — %s\n  %s\n  pages/%s.md" % (
            h.title, _since_phrase(h.when, h.author, h.pre_history), h.line, h.page
        )
        return text + ("\n  Today: %s." % h.today_note if h.today_note else "")

    same = [h for h in hits if h.still_true]
    changed = [h for h in hits if not h.still_true]
    parts = ["What memory said on %s about '%s':" % (day, query)]
    if same:
        parts += [block(h) for h in same]
    if changed:
        parts.append("No longer true today:" if same else "All of these have since changed:")
        parts += [block(h) for h in changed]
    return "\n\n".join(parts)
