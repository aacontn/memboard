"""Source registry of a memory (`sources.md`): what external files were read to build it and which pages
absorbed each one.

Prevents silent drift: an unlisted source in a tracked location has not been read yet, and a source whose
digest changed carries updates not yet reflected in memory. Accepts both current English headings/markers
(`## Tracked locations`, `## Read`, `## Removed`, `skip:`, `(intro)`) and legacy Spanish equivalents
(`## Lugares que se siguen`, `## Leídas`, `## Sacadas`, `no entra:`, `(inicio)`).
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import guard, layout, plug
from . import page as pg

INTRO = "(intro)"
LEGACY_INTRO = "(inicio)"

_ENTRY_RE = re.compile(r"^- `([^`]+)`(?: · ([0-9a-f]{16}))? · (.+?)\s*$")
_LOCATION_RE = re.compile(r"^- `([^`]+)`\s*$")
_LINK_RE = re.compile(r"\[\[([^\]|#]+)")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_H2_RE = re.compile(r"^##\s+(.*?)\s*#*\s*$")


@dataclass
class SourceEntry:
    source: str
    digest: str
    target: str
    line: int

    def pages(self) -> List[str]:
        return [p.strip() for p in _LINK_RE.findall(self.target) if p.strip()]

    def is_skipped(self) -> bool:
        lowered = self.target.strip().lower()
        return lowered.startswith("skip") or lowered.startswith("no entra")


@dataclass
class SourceRegistry:
    locations: List[str] = field(default_factory=list)
    entries: List[SourceEntry] = field(default_factory=list)


@dataclass
class SourceCheck:
    unread: List[str] = field(default_factory=list)        # present on disk in tracked locations, not listed
    changed: List[str] = field(default_factory=list)       # digest on disk differs from stamped digest
    unstamped: List[str] = field(default_factory=list)     # listed in Read without a 16-hex digest
    missing_page: List[str] = field(default_factory=list)  # references a `[[page]]` that does not exist
    no_target: List[str] = field(default_factory=list)     # neither `[[page]]` links nor `skip:`
    unavailable: List[str] = field(default_factory=list)   # tracked location or source path currently missing
    up_to_date: int = 0

    @property
    def ok(self) -> bool:
        return not (self.unread or self.changed or self.missing_page or self.no_target)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _resolve_path(written: str, home: Path, memory: Optional[Path] = None) -> Path:
    """Resolve a path written in `sources.md`. Paths that are neither absolute nor `~/...` live inside
    the memory folder itself (e.g. `origins/chatgpt/...`) so they travel across machines."""
    if written == "~":
        return home
    if written.startswith("~/") or written.startswith("~\\"):
        return home / written[2:]
    path = Path(written)
    return Path(memory) / path if memory is not None and not path.is_absolute() else path


def _display_path(path: Path, home: Path, memory: Optional[Path] = None) -> str:
    if memory is not None:
        for base in (Path(memory), Path(memory).resolve()):
            try:
                return path.relative_to(base).as_posix()
            except ValueError:
                pass
    for base in (home, home.resolve()):
        try:
            return "~/" + path.relative_to(base).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def _read_clean(path: Path) -> str:
    """Read a source file stripping any Memboard plug block, so plugging a file never counts as a source edit."""
    text = path.read_text(encoding="utf-8", errors="replace")
    parts = plug.split_block(text)
    return parts[0] + parts[2] if parts else text


def sections_of(text: str) -> List[Tuple[str, str]]:
    """Split `text` by `##` headings outside fenced code blocks; text before the first `##` is `(intro)`."""
    parts: List[Tuple[str, List[str]]] = [(INTRO, [])]
    inside = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            inside = not inside
        heading = None if inside else _H2_RE.match(line)
        if heading:
            parts.append((heading.group(1), []))
        parts[-1][1].append(line)
    return [(title, "\n".join(lines)) for title, lines in parts if "\n".join(lines).strip()]


def _classify_section(raw_heading: str) -> str:
    norm = pg.normalize(raw_heading.strip())
    if norm.startswith("tracked locations") or norm.startswith("lugares"):
        return "locations"
    if norm == "read" or norm.startswith("read ") or norm.startswith("leida"):
        return "read"
    if norm.startswith("removed") or norm.startswith("sacada"):
        return "removed"
    return ""


def read_registry(memory: Path) -> SourceRegistry:
    """Parse `sources.md` (or legacy `fuentes.md`) ignoring fenced code examples and `## Removed` entries."""
    registry = SourceRegistry()
    path = layout.sources_path(Path(memory))
    if not path.is_file():
        return registry
    section_kind = ""
    inside_fence = False
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if _FENCE_RE.match(line):
            inside_fence = not inside_fence
            continue
        if inside_fence:
            continue
        if line.startswith("## "):
            section_kind = _classify_section(line[3:])
            continue
        if section_kind == "locations":
            loc = _LOCATION_RE.match(line)
            if loc:
                registry.locations.append(loc.group(1))
        elif section_kind == "read":
            ent = _ENTRY_RE.match(line)
            if ent:
                registry.entries.append(SourceEntry(ent.group(1), ent.group(2) or "", ent.group(3), line_no))
    return registry


def expected_sources(
    locations: List[str],
    home: Path,
    memory: Optional[Path] = None,
) -> Tuple[Dict[str, str], List[str]]:
    """Return `(available_digests, unavailable_locations)` for `locations` right now.

    A location may be a folder (every `.md` inside), a single file, or `path.md#` (each `##` section)."""
    home = Path(home)
    mem_path = Path(memory) if memory is not None else None
    available: Dict[str, str] = {}
    missing: List[str] = []
    for loc in locations:
        by_sections = loc.endswith("#")
        path = _resolve_path(loc.rstrip("#"), home, mem_path)
        if path.is_dir():
            for md_file in sorted(path.glob("*.md")):
                available[_display_path(md_file, home, mem_path)] = digest(_read_clean(md_file))
        elif path.is_file():
            text = _read_clean(path)
            shown = _display_path(path, home, mem_path)
            if by_sections:
                for title, body in sections_of(text):
                    available[shown + "#" + title] = digest(body)
            else:
                available[shown] = digest(text)
        else:
            missing.append(loc)
    return available, missing


def _match_available_key(source: str, available: Dict[str, str]) -> Optional[str]:
    if source in available:
        return source
    if source.endswith("#" + LEGACY_INTRO):
        alt = source[: -len(LEGACY_INTRO)] + INTRO
        if alt in available:
            return alt
    return None


def _existing_page_names(memory: Path) -> set:
    memory = Path(memory)
    names = set()
    for folder in (memory / layout.LEGACY_PAGES_DIR, memory / layout.PAGES_DIR):
        if folder.is_dir():
            for p in folder.glob("*.md"):
                if p.is_file():
                    names.add(p.stem)
    return names


def check(memory: Path, home: Optional[Path] = None) -> SourceCheck:
    """Compare `sources.md` against tracked locations and existing memory pages."""
    memory = Path(memory)
    home = Path(home) if home is not None else Path.home()
    registry = read_registry(memory)
    available, missing_locs = expected_sources(registry.locations, home, memory)
    result = SourceCheck(unavailable=list(missing_locs))
    page_names = _existing_page_names(memory)
    seen = set()
    for entry in registry.entries:
        matched_key = _match_available_key(entry.source, available)
        seen.add(matched_key or entry.source)
        if not entry.is_skipped():
            targets = entry.pages()
            if not targets:
                result.no_target.append(entry.source)
            for page_name in targets:
                if page_name not in page_names:
                    result.missing_page.append("%s → [[%s]]" % (entry.source, page_name))
        if matched_key is None:
            if not any(entry.source.startswith(m.rstrip("#")) for m in missing_locs):
                result.unavailable.append(entry.source)
        elif not entry.digest:
            result.unstamped.append(entry.source)
        elif entry.digest != available[matched_key]:
            result.changed.append(entry.source)
        else:
            result.up_to_date += 1
    result.unread = [src for src in available if src not in seen]
    return result


def stamp(memory: Path, home: Optional[Path] = None) -> int:
    """Stamp today's digest onto unstamped lines in `sources.md`. Never overwrites an existing digest."""
    memory = Path(memory)
    home = Path(home) if home is not None else Path.home()
    registry = read_registry(memory)
    available, _ = expected_sources(registry.locations, home, memory)
    path = layout.sources_path(memory)
    if not path.is_file():
        return 0
    lines = path.read_text(encoding="utf-8").splitlines()
    stamped = 0
    for entry in registry.entries:
        matched_key = _match_available_key(entry.source, available)
        if not entry.digest and matched_key is not None:
            lines[entry.line - 1] = "- `%s` · %s · %s" % (entry.source, available[matched_key], entry.target)
            stamped += 1
    if stamped:
        guard.write_atomic(path, "\n".join(lines) + "\n")
    return stamped
