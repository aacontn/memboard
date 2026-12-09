"""Working-directory context builder: collects what the memory knows about where an agent is working.

A page matches the working folder if its slug/title matches a path segment (`clients/acme-web` -> `acme-web`),
or if one of its `locations` equals, contains, or lies inside the folder (comparing real resolved paths).
Pages found by a search query and linked neighbors are added with lower priority. `Always read` pages and
superseded pages (`superseded-by`) are excluded (the replacement page enters instead).

Only current facts are included: no frontmatter, no H1 title, no `## Before` section, and expired lines
tagged `(expires YYYY-MM-DD)` are explicitly labeled as expired. Read-only.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Set, Tuple

from . import layout
from . import page as pg
from .redact import redact

MAX_CHARS = 3500
BY_QUERY_LIMIT = 3
NEIGHBOR_LIMIT = 4
MAX_HOPS = 5

DIRECT_WEIGHT = 100.0
INSIDE_WEIGHT = 1.5
QUERY_WEIGHT = 20.0
NEIGHBOR_WEIGHT = 10.0

SEP = "\n\n"
MIN_SNIPPET = 600
SUMMARY_RESERVE = 0.4

_BEFORE_RE = re.compile(r"^##\s+(?:before|antes)\s*#*\s*$")
_HEADING_RE = re.compile(r"^#{1,2}\s")
_TITLE_RE = re.compile(r"^#\s")
_EXPIRES_RE = re.compile(
    r"\(\s*(?:expires|until|vence|hasta)\s+(?:on\s+|el\s+)?(\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4})\s*\)\s*[.,;:]?\s*$",
    re.IGNORECASE,
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SLASHES_RE = re.compile(r"[\\/]+")
_LOC_SEP = " · "


@dataclass
class ContextResult:
    text: str = ""
    pages: List[Tuple[str, str]] = field(default_factory=list)   # (page_name, reason) in order
    summarized: List[str] = field(default_factory=list)          # truncated or summary-only pages


# --- Name and path matching ---

def _comparable(text: str) -> str:
    """Normalize names and folder segments so `Acme Web`, `acme-web`, and `Acme_Web` match equally."""
    return " ".join(pg.normalize(text or "").replace("-", " ").replace("_", " ").split())


def _parts(path_str: str) -> List[str]:
    p = Path(path_str)
    return [part for part in p.parts if part != p.anchor]


def _real(path_str: str) -> str:
    try:
        return os.path.realpath(path_str)
    except (OSError, ValueError):
        return os.path.abspath(path_str)


def _display_path(path_str: str) -> str:
    home_str = str(Path.home())
    if path_str == home_str or path_str.startswith(home_str + os.sep):
        return "~" + path_str[len(home_str):]
    return path_str


def _is_absolute(path_str: str) -> bool:
    return path_str.startswith(("/", "~")) or bool(_DRIVE_RE.match(path_str)) or os.path.isabs(path_str)


def _location_paths(location: str) -> List[str]:
    """Extract path-like tokens from a `Place · detail` location string."""
    _, has_sep, detail = location.partition(_LOC_SEP)
    detail = (detail if has_sep else location).strip()
    head, _, rest = detail.partition(" (")
    rest = rest.strip().rstrip(")").strip()

    def split_items(raw: str) -> List[str]:
        items: List[str] = []
        for chunk in re.split(r"\s+(?:and|y)\s+", raw):
            cleaned = chunk.strip().strip("`\"'«»").rstrip(".,;:").strip()
            if cleaned:
                items.append(cleaned)
        return items

    head_items = split_items(head)
    candidates = list(head_items)
    for item in split_items(rest):
        candidates.append(item)
        if len(head_items) == 1 and not _is_absolute(item):
            candidates.append(head_items[0].rstrip("/\\") + "/" + item)
    out: List[str] = []
    for cand in candidates:
        if not cand or "://" in cand or cand.startswith("www."):
            continue
        if not (_is_absolute(cand) or "/" in cand or "\\" in cand):
            continue
        if cand not in out:
            out.append(cand)
    return out


def _is_broad(segments: List[str], home_segments: List[str]) -> bool:
    """True for filesystem roots, top-level mount points (`/mnt/drive`, `C:\\`), `$HOME`, or parents of `$HOME`."""
    if len(segments) <= 1:
        return True
    if len(segments) == 2 and segments[0] in ("volumes", "media", "mnt"):
        return True
    return bool(home_segments) and len(segments) <= len(home_segments) and home_segments[:len(segments)] == segments


def _match_path(path_str: str, folder_keys: List[str], home: Path) -> Optional[Tuple[float, str]]:
    """Score a location path against `folder_keys`, returning `(weight, relation)` (`contains` or `inside`)."""
    total = len(folder_keys)
    home_keys = [_comparable(t) for t in _parts(_real(str(home)))]
    broad_folder = _is_broad(folder_keys, home_keys)
    if _is_absolute(path_str):
        if path_str == "~" or path_str.startswith(("~/", "~\\")):
            path_str = str(home) + path_str[1:]
        elif path_str.startswith("~"):
            return None
        loc_keys = [_comparable(t) for t in _parts(_real(path_str))]
        if not loc_keys or _is_broad(loc_keys, home_keys):
            return None
        if broad_folder and len(loc_keys) > total:
            return None
        if len(loc_keys) <= total and folder_keys[:len(loc_keys)] == loc_keys:
            return DIRECT_WEIGHT + len(loc_keys) - 1, "contains"
        if len(loc_keys) > total and loc_keys[:total] == folder_keys:
            return DIRECT_WEIGHT + total - 1 - INSIDE_WEIGHT, "inside"
        return None
    segments = [t for t in _SLASHES_RE.split(path_str) if t and t != "."]
    if not segments or ".." in segments:
        return None
    loc_keys = [_comparable(t) for t in segments]
    length = len(loc_keys)
    for start in range(total - length, -1, -1):
        if folder_keys[start:start + length] == loc_keys:
            return DIRECT_WEIGHT + start + length - 1, "contains"
    if broad_folder:
        return None
    for common in range(min(length - 1, total), 0, -1):
        if folder_keys[total - common:] == loc_keys[:common]:
            return DIRECT_WEIGHT + total - 1 - INSIDE_WEIGHT, "inside"
    return None


# --- Current page content ---

def _parse_date(text: str) -> Optional[date]:
    parts = text.split("-")
    try:
        nums = [int(p) for p in parts]
        if len(parts[0]) == 4:
            return date(nums[0], nums[1], nums[2])
        return date(nums[2], nums[1], nums[0])
    except (ValueError, IndexError):
        return None


def current_body(page: pg.Page, today: Optional[date] = None) -> str:
    """Return page body without H1 title or `## Before`/`## Antes`. Expired facts stay with an expiry marker."""
    today = today or date.today()
    raw_lines = page.body.splitlines()
    plain_lines = pg.strip_code(page.body).splitlines()
    out: List[str] = []
    in_before, before_title = False, True
    for idx, line in enumerate(raw_lines):
        plain = plain_lines[idx] if idx < len(plain_lines) else line
        if _HEADING_RE.match(plain):
            if before_title and _TITLE_RE.match(plain):
                before_title, in_before = False, False
                continue
            in_before = bool(_BEFORE_RE.match(pg.normalize(plain.strip())))
        if in_before:
            continue
        exp = _EXPIRES_RE.search(plain)
        if exp:
            exp_date = _parse_date(exp.group(1))
            if exp_date is not None and exp_date < today:
                indent = line[:len(line) - len(line.lstrip())]
                stripped = line.strip()
                bullet = re.match(r"^([-*+]|\d+[.)])\s+", stripped)
                prefix = bullet.group(0) if bullet else ""
                line = "%s%sExpired (on %s): %s" % (indent, prefix, exp_date.isoformat(), stripped[len(prefix):])
        if not line.strip() and (not out or not out[-1].strip()):
            continue
        out.append(line.rstrip())
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


# --- Page selection ---

def _read_pages(memory: Path) -> Dict[str, pg.Page]:
    out: Dict[str, pg.Page] = {}
    folder = layout.pages_dir(memory)
    try:
        paths = sorted(folder.glob("*.md"))
    except OSError:
        return out
    for path in paths:
        try:
            if path.is_file():
                out[path.stem] = pg.read(path)
        except Exception:
            continue
    return out


def _always_read(memory: Path) -> Set[str]:
    try:
        idx = pg.read_index(memory)
        names: Set[str] = set()
        for title, _ in idx.sections:
            if pg.is_always_read(title):
                names.update(idx.names(title))
        return names
    except Exception:
        return set()


def _replacement(page: pg.Page) -> str:
    return page.superseded_by.strip()


class _Selected:
    """Selected pages along with their highest-priority inclusion score and reason."""

    def __init__(self, all_pages: Dict[str, pg.Page], always: Set[str]):
        self.all_pages = all_pages
        self.always = always
        self.scores: Dict[str, float] = {}
        self.reasons: Dict[str, str] = {}

    def current_for(self, name: str) -> Optional[str]:
        seen: List[str] = []
        while name in self.all_pages and _replacement(self.all_pages[name]):
            if name in seen or len(seen) >= MAX_HOPS:
                return None
            seen.append(name)
            name = _replacement(self.all_pages[name])
        if name not in self.all_pages or name in self.always:
            return None
        return name

    def add(self, name: str, score: float, reason: str) -> bool:
        final = self.current_for(name)
        if final is None:
            return False
        if final != name:
            reason = "supersedes [[%s]], which %s" % (name, reason)
        if score > self.scores.get(final, float("-inf")):
            self.scores[final], self.reasons[final] = score, reason
        return True

    def ordered(self) -> List[str]:
        return sorted(self.scores, key=lambda n: (-self.scores[n], n))


def _by_folder(selected: _Selected, real: str, home: Path) -> None:
    parts = _parts(real)
    keys = [_comparable(p) for p in parts]
    start_depth = 0
    home_parts = _parts(_real(str(home)))
    if home_parts and [_comparable(p) for p in home_parts] == keys[:len(home_parts)]:
        start_depth = len(home_parts)
    for name, page in selected.all_pages.items():
        own = {_comparable(name), _comparable(page.title)} - {""}
        for depth in range(len(keys) - 1, start_depth - 1, -1):
            if keys[depth] in own:
                selected.add(name, DIRECT_WEIGHT + depth, "matches folder '%s'" % parts[depth])
                break
        for loc in page.locations:
            for loc_path in _location_paths(str(loc)):
                matched = _match_path(loc_path, keys, home)
                if matched is None:
                    continue
                score, relation = matched
                reason = (
                    "location '%s' matches or contains this folder" if relation == "contains"
                    else "location '%s' is inside this folder"
                ) % loc
                selected.add(name, score, reason)


def _by_query(selected: _Selected, memory: Path, query: str, home: Optional[Path],
              env: Optional[Dict[str, str]]) -> None:
    from . import search
    try:
        hits = search.search(memory, query, 10, home, env)
    except Exception:
        return
    added = 0
    for hit in hits:
        if added >= BY_QUERY_LIMIT:
            break
        if selected.current_for(hit.page) in selected.scores:
            continue
        if selected.add(hit.page, QUERY_WEIGHT - added, "matched search '%s'" % query):
            added += 1


def _neighbors(selected: _Selected, today: date) -> None:
    touched = selected.ordered()
    candidates: List[Tuple[str, str]] = []
    for name in touched:
        for linked in pg.links(current_body(selected.all_pages[name], today)):
            candidates.append((linked, "linked by [[%s]]" % name))
    for name, page in selected.all_pages.items():
        try:
            outgoing = pg.links(current_body(page, today))
        except Exception:
            continue
        for t in touched:
            if t in outgoing:
                candidates.append((name, "links to [[%s]]" % t))
                break
    added = 0
    for name, reason in candidates:
        if added >= NEIGHBOR_LIMIT:
            break
        final = selected.current_for(name)
        if final is None or final in selected.scores:
            continue
        if selected.add(name, NEIGHBOR_WEIGHT - added * 0.01, reason):
            added += 1


# --- Assembler ---

def _max_chars(memory: Path, home: Optional[Path], env: Optional[Dict[str, str]]) -> int:
    try:
        from . import config
        return max(int(config.get(memory, "context.max_chars", home, env)), 0)
    except Exception:
        return MAX_CHARS


def _format_block(name: str, page: pg.Page, today: date) -> str:
    head = "### %s ([[%s]])" % (page.title or name, name)
    if page.updated.strip():
        head += " · updated %s" % page.updated.strip()
    body = current_body(page, today) or page.summary
    return head + ("\n" + body if body else "")


def _truncate(block: str, limit: int, cont: str) -> Optional[str]:
    tail = "\n… " + cont
    lines = block.splitlines()
    out: List[str] = []
    used = len(tail)
    for line in lines:
        if used + len(line) + 1 > limit:
            break
        out.append(line)
        used += len(line) + 1
    if len(out) < 2:
        return None
    if sum(1 for ln in out if ln.lstrip().startswith(("```", "~~~"))) % 2:
        if used + 4 > limit:
            out.pop()
        out.append("```")
    return "\n".join(out).rstrip() + tail


def build(memory: Path, folder: Optional[Path] = None, query: str = "", max_chars: Optional[int] = None,
          today: Optional[date] = None, home: Optional[Path] = None,
          env: Optional[Mapping[str, str]] = None) -> ContextResult:
    """Assemble relevant memory context for `folder` (defaults to cwd) up to `max_chars`."""
    memory = Path(memory)
    env_dict = dict(env) if env is not None else None
    budget = _max_chars(memory, home, env_dict) if max_chars is None else max(int(max_chars), 0)
    if budget <= 0:
        return ContextResult()
    today = today or date.today()
    try:
        real = _real(str(folder if folder is not None else Path.cwd()))
    except OSError:
        return ContextResult()

    selected = _Selected(_read_pages(memory), _always_read(memory))
    _by_folder(selected, real, Path(home) if home is not None else Path.home())
    if selected.scores:
        _neighbors(selected, today)
    if query and query.strip():
        _by_query(selected, memory, query, home, env_dict)
    if not selected.scores:
        return ContextResult()

    pages_rel = layout.pages_dir(memory).name
    shown_mem = _display_path(str(memory))
    header = (
        "Memboard — what your memory knows about the current working folder (%s). Current facts only; "
        "expired items are marked. Memory lives at %s; to search more: memboard search <words>."
        % (_display_path(real), shown_mem)
    )
    overflow_note = "Other relevant pages (did not fit in full; open in %s):" % os.path.join(
        shown_mem, pages_rel, "<name>.md"
    )

    def summary_cost(lines: List[str]) -> int:
        return len(SEP) + len(overflow_note) + sum(1 + len(ln) for ln in lines) if lines else 0

    def one_liner(name: str) -> str:
        page = selected.all_pages[name]
        return redact("- [[%s]] — %s" % (name, " ".join((page.summary or page.title or "").split())))[0]

    order = selected.ordered()
    used = len(header)
    full_blocks: List[str] = []
    summary_lines: List[str] = []
    included: List[Tuple[str, str]] = []
    summarized: List[str] = []
    for idx, name in enumerate(order):
        page = selected.all_pages[name]
        try:
            block = redact(_format_block(name, page, today))[0]
        except Exception:
            continue
        if used + len(SEP) + len(block) + summary_cost(summary_lines) <= budget:
            full_blocks.append(block)
            used += len(SEP) + len(block)
            included.append((name, selected.reasons[name]))
            continue
        if not full_blocks:
            rest_cost = sum(1 + len(one_liner(other)) for other in order[idx + 1:])
            reserve = min(rest_cost + (len(SEP) + len(overflow_note) if rest_cost else 0), int(budget * SUMMARY_RESERVE))
            room = budget - used - len(SEP) - reserve
            cont = "(continued in %s)" % os.path.join(shown_mem, pages_rel, name + ".md")
            cut = _truncate(block, room, cont) if room >= MIN_SNIPPET else None
            if cut is not None:
                full_blocks.append(cut)
                used += len(SEP) + len(cut)
                summarized.append(name)
                included.append((name, selected.reasons[name]))
                continue
        line = one_liner(name)
        if used + summary_cost(summary_lines + [line]) > budget:
            continue
        summary_lines.append(line)
        summarized.append(name)
        included.append((name, selected.reasons[name]))
    if not included:
        return ContextResult()

    text = SEP.join([header] + full_blocks)
    if summary_lines:
        text += SEP + overflow_note + "\n" + "\n".join(summary_lines)
    return ContextResult(text=text[:budget], pages=included, summarized=summarized)
