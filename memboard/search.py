"""Model-free keyword search across a memory folder.

Matches query words as prefixes (case- and accent-insensitive) across page name, title, aliases,
summary, and body. Uses the disposable per-host SQLite FTS5 index (`index.py`) when available, and falls
back transparently to scanning pages directly if the index is unavailable or `MEMBOARD_NO_INDEX=1` is set.

Current facts are ranked before superseded facts (`## Before`/`## Antes`) or expired lines
(`(expires YYYY-MM-DD)`/`(vence YYYY-MM-DD)`). Read-only.
"""
from __future__ import annotations

import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import context, layout
from . import page as pg

NO_INDEX_ENV = "MEMBOARD_NO_INDEX"
LEGACY_NO_INDEX_ENV = "MEMBOARD_SIN_INDICE"

STOPWORDS = frozenset((
    "the a an and or in on of to for with by from as is at it this that be are was were "
    "de la el los las y o en que con por para un una del al se su es"
).split())
IN_NAME = 6
IN_SUMMARY = 4
BODY_CAP = 5
SNIPPET_CAP = 200

_SEP_RE = re.compile(r"[\W_]+")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_UNTIL_RE = re.compile(r"^(?:until|hasta)\s+(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4})\s*:\s*(.*)$", re.IGNORECASE)
_EXPIRES_TAG_RE = re.compile(
    r"\s*\(\s*(?:expires|until|vence|hasta)\s+(?:on\s+|el\s+)?(?:\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4})\s*\)\s*([.,;:]?)\s*$",
    re.IGNORECASE,
)


@dataclass
class SearchResult:
    page: str
    title: str
    summary: str
    score: float
    snippet: str
    current: bool = True


@dataclass
class BodyLine:
    """One non-empty line in a page body together with temporal validity metadata."""
    number: int
    text: str
    in_before: bool
    until: Optional[str]
    expires: Optional[date]
    content: str

    def is_current(self, today: date) -> bool:
        return not self.in_before and (self.expires is None or self.expires >= today)

    def expired_text(self) -> str:
        if self.in_before:
            return (
                "No longer current (until %s): %s" % (self.until, self.content)
                if self.until else "No longer current: %s" % self.content
            )
        return "No longer current (expired %s): %s" % (self.expires.isoformat() if self.expires else "", self.content)


def _iso_date(text: str) -> Optional[str]:
    parsed = context._parse_date(text)
    return parsed.isoformat() if parsed else None


def parse_lines(body: str) -> List[BodyLine]:
    """Parse non-empty lines of `body`, recognizing both `## Before` and legacy `## Antes` sections."""
    raw_lines = body.splitlines()
    plain_lines = pg.strip_code(body).splitlines()
    out: List[BodyLine] = []
    in_before, before_title = False, True
    for idx, line in enumerate(raw_lines):
        if not line.strip():
            continue
        plain = plain_lines[idx] if idx < len(plain_lines) else line
        if context._HEADING_RE.match(plain):
            if before_title and context._TITLE_RE.match(plain):
                before_title, in_before = False, False
            else:
                in_before = bool(context._BEFORE_RE.match(pg.normalize(plain.strip())))
                if in_before:
                    continue
        bullet = _BULLET_RE.match(line)
        unbulletted = line[bullet.end():].strip() if bullet else line.strip()
        until = expires = None
        if in_before:
            content = unbulletted
            matched = _UNTIL_RE.match(unbulletted)
            if matched and _iso_date(matched.group(1)):
                until, content = _iso_date(matched.group(1)), matched.group(2).strip()
        else:
            content = unbulletted
            tag = context._EXPIRES_RE.search(plain)
            if tag:
                expires = context._parse_date(tag.group(1))
                if expires is not None:
                    content = _EXPIRES_TAG_RE.sub(lambda m: m.group(1), unbulletted).rstrip()
        out.append(BodyLine(
            number=idx + 1,
            text=line,
            in_before=in_before,
            until=until,
            expires=expires,
            content=" ".join(content.split()),
        ))
    return out


def split_before(body: str) -> Tuple[str, str]:
    """Return `(current_text, before_text)` excluding the `## Before`/`## Antes` heading line itself."""
    before_nums = {ln.number for ln in parse_lines(body) if ln.in_before}
    plain_lines = pg.strip_code(body).splitlines()
    outside: List[str] = []
    inside: List[str] = []
    for num, line in enumerate(body.splitlines(), 1):
        plain = plain_lines[num - 1] if num - 1 < len(plain_lines) else line
        if num in before_nums:
            inside.append(line)
        elif not context._BEFORE_RE.match(pg.normalize(plain.strip())):
            outside.append(line)
    return "\n".join(outside), "\n".join(inside)


def _words(text: str) -> List[str]:
    return [w for w in _SEP_RE.split(pg.normalize(text)) if w]


def query_words(query: str) -> List[str]:
    """Return normalized unique content words (>=2 chars) from `query`."""
    out: List[str] = []
    for word in _words(query or ""):
        if len(word) >= 2 and word not in STOPWORDS and word not in out:
            out.append(word)
    return out


def _matches(word: str, target_words: List[str]) -> bool:
    return any(tw.startswith(word) for tw in target_words)


def _by_alias(page: pg.Page, terms: List[str], seen_words: List[str]) -> List[str]:
    known = _words(page.name.replace("-", " ")) + _words(page.title) + seen_words
    missing = [t for t in terms if not _matches(t, known)]
    return [a for a in pg.aliases_of(page) if any(_matches(t, _words(a)) for t in missing)]


def _head_words(page: pg.Page) -> List[str]:
    return (
        _words(page.name.replace("-", " "))
        + _words(page.title)
        + [w for a in pg.aliases_of(page) for w in _words(a)]
        + [w for loc in page.locations for w in _words(str(loc))]
    )


def _pick_snippet(page: pg.Page, terms: List[str], today: Optional[date] = None) -> Tuple[str, bool]:
    today = today or date.today()
    current_lines: List[Tuple[int, str]] = []
    old_lines: List[Tuple[int, BodyLine]] = []
    for line in parse_lines(page.body):
        hits = sum(1 for t in terms if _matches(t, _words(line.text)))
        if not hits:
            continue
        if line.is_current(today):
            current_lines.append((hits, line.text))
        else:
            old_lines.append((hits, line))
    outside = _head_words(page) + _words(page.summary)
    outside_hit = any(_matches(t, outside) for t in terms)
    is_current = bool(current_lines) or outside_hit or not old_lines

    best, count = "", 0
    for hits, txt in current_lines:
        if hits > count:
            best, count = txt, hits
    if not count and not is_current:
        for hits, bl in old_lines:
            if hits > count:
                best, count = bl.expired_text(), hits
    text = " ".join(best.split()) if count else page.summary
    aliases = _by_alias(page, terms, _words(text))
    if aliases:
        noun = "is an alias of" if len(aliases) == 1 else "are aliases of"
        text = "%s %s '%s'. %s" % (" and ".join("'%s'" % a for a in aliases), noun, page.title, text)
        text = " ".join(text.split())
    return (text if not count and not aliases else text[:SNIPPET_CAP]), is_current


def _no_index(env: Optional[Dict[str, str]]) -> bool:
    for source in (os.environ, env or {}):
        for var in (NO_INDEX_ENV, LEGACY_NO_INDEX_ENV):
            if source.get(var, "").strip() not in ("", "0"):
                return True
    return False


def _current_first(results: List[SearchResult]) -> List[SearchResult]:
    return [r for r in results if r.current] + [r for r in results if not r.current]


def _with_index(memory: Path, query_text: str, limit: int, terms: List[str], home: Optional[Path],
                env: Optional[Dict[str, str]], today: Optional[date] = None) -> List[SearchResult]:
    from . import index
    try:
        index.refresh(memory, home, env)
    except index.Busy:
        pass
    out: List[SearchResult] = []
    pdir = layout.pages_dir(memory)
    for hit in index.query(memory, query_text, limit + max(limit, 10), home, env):
        try:
            page = pg.read(pdir / (hit.name + ".md"))
        except OSError:
            continue
        snippet, is_current = _pick_snippet(page, terms, today)
        out.append(SearchResult(
            page=hit.name, title=page.title, summary=page.summary, score=hit.score,
            snippet=snippet, current=is_current,
        ))
    return _current_first(out)[:limit]


def _scan_search(memory: Path, query_text: str, limit: int = 10, today: Optional[date] = None) -> List[SearchResult]:
    terms = query_words(query_text)
    if not terms or limit <= 0:
        return []
    full: List[SearchResult] = []
    partial: List[Tuple[SearchResult, int]] = []
    for name, page in pg.pages(memory).items():
        head = (
            _words(name.replace("-", " "))
            + _words(page.title)
            + [w for a in pg.aliases_of(page) for w in _words(a)]
        )
        summary = _words(page.summary)
        body = _words(page.body)
        score, matched = 0.0, 0
        for term in terms:
            pts = 0
            if _matches(term, head):
                pts += IN_NAME
            if _matches(term, summary):
                pts += IN_SUMMARY
            pts += min(sum(1 for w in body if w.startswith(term)), BODY_CAP)
            if pts:
                matched += 1
                score += pts
        if not matched:
            continue
        snippet, is_current = _pick_snippet(page, terms, today)
        res = SearchResult(page=name, title=page.title, summary=page.summary, score=score,
                           snippet=snippet, current=is_current)
        if matched == len(terms):
            full.append(res)
        else:
            partial.append((res, matched))
    if full:
        chosen = full
    else:
        chosen = []
        for res, matched in partial:
            res.score = res.score * matched / len(terms)
            chosen.append(res)
    chosen.sort(key=lambda r: (not r.current, -r.score, r.page))
    return chosen[:limit]


def search(memory: Path, query: str, limit: int = 10, home: Optional[Path] = None,
           env: Optional[Dict[str, str]] = None, today: Optional[date] = None) -> List[SearchResult]:
    """Search `memory` for `query`, returning up to `limit` results ranked best-first."""
    memory = Path(memory)
    terms = query_words(query)
    if not terms or limit <= 0:
        return []
    if not _no_index(env):
        from . import index
        try:
            return _with_index(memory, query, limit, terms, home, env, today)
        except (index.NoIndex, sqlite3.Error, OSError, ValueError):
            pass
    return _scan_search(memory, query, limit, today)
