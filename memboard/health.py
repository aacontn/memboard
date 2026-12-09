"""Model-free health check for a memory folder.

Detects broken wiki-links, unindexed pages, missing index targets, incomplete frontmatter headers,
secret-like strings (reporting only location and credential kind, never values), and potential duplicate
pages by slug, title, or aliases. Read-only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import config, layout
from . import page as pg
from .redact import LEGACY_REDACTED, REDACTED, secret_kind

_LINK_RE = re.compile(r"\[\[([^\]|#]+)")
_FIELD_RE = re.compile(r"^([A-Za-zñ][\w-]*):")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
REQUIRED_KEYS = ("summary", "updated", "authors")


@dataclass
class Health:
    pages: int = 0
    bytes: int = 0
    broken_links: List[str] = field(default_factory=list)
    unindexed: List[str] = field(default_factory=list)
    missing_pages: List[str] = field(default_factory=list)
    headers: List[str] = field(default_factory=list)
    secrets: List[str] = field(default_factory=list)
    missing_log: bool = False
    warnings: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not (
            self.broken_links
            or self.unindexed
            or self.missing_pages
            or self.headers
            or self.secrets
            or self.missing_log
        )


def _without_code(text: str) -> str:
    lines, inside = [], False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            inside = not inside
            continue
        if not inside:
            lines.append(_INLINE_CODE_RE.sub("", line))
    return "\n".join(lines)


def raw_header(text: str) -> Dict[str, str]:
    """Parse raw YAML frontmatter keys, normalizing legacy Spanish keys to canonical English."""
    lines = text.splitlines()
    fields: Dict[str, str] = {}
    if not lines or lines[0].strip() != "---":
        return fields
    for line in lines[1:]:
        if line.strip() == "---":
            break
        match = _FIELD_RE.match(line)
        if match:
            raw_key = match.group(1)
            ck = pg.canonical_key(raw_key)
            val = line.split(":", 1)[1].strip()
            if ck not in fields or raw_key == ck:
                fields[ck] = val
    return fields


def _kb(bytes_: int) -> str:
    return "%.1f" % (bytes_ / 1024.0)


def _warnings(memory: Path, page_files: Dict[str, Path], today: date) -> List[str]:
    settings = config.read_all(memory)
    long_limit = int(settings["page.long_kb"]) * 1024
    stale_days = int(settings["page.stale_days"])
    always_limit = int(settings["always_read.max_kb"]) * 1024
    out: List[str] = []
    for name, path in page_files.items():
        rel = path.relative_to(memory).as_posix()
        size = path.stat().st_size
        if size > long_limit:
            out.append("%s: long page (%s KB); consider splitting it" % (rel, _kb(size)))
        updated = raw_header(path.read_text(encoding="utf-8", errors="replace")).get("updated", "")
        try:
            dt = datetime.strptime(updated.strip(), "%Y-%m-%d").date()
        except ValueError:
            continue
        if (today - dt).days > stale_days:
            out.append("%s: not updated since %s" % (rel, dt.isoformat()))
    always = [n for n in pg.read_index(memory).names(pg.ALWAYS_READ) if n in page_files]
    total_always = sum(page_files[n].stat().st_size for n in dict.fromkeys(always))
    if total_always > always_limit:
        out.append(
            "Pages in 'Always read' total %s KB; keep them under %d KB because every agent reads them at startup"
            % (_kb(total_always), int(settings["always_read.max_kb"]))
        )
    return out


_HOW_LABEL = {"name": "the slug", "title": "the title", "alias": "an alias"}


def _name_key(text: str) -> str:
    return " ".join(pg.normalize(str(text).replace("-", " ")).split())


def _superseded_by(page: pg.Page) -> str:
    val = page.fields.get("superseded-by", "")
    if isinstance(val, list):
        val = val[0] if val else ""
    return str(val).strip().strip("[]").strip()


def possible_duplicates(all_pages: Dict[str, pg.Page]) -> List[Tuple[str, str, str, str, str]]:
    """Return `(first, second, matched_text, kind_in_first, kind_in_second)` for pages whose slug,
    title, or alias match after normalizing case, accents, and hyphens (unless one supersedes the other)."""
    by_key: Dict[str, Dict[str, Tuple[str, str]]] = {}
    for name in sorted(all_pages):
        page = all_pages[name]
        for how, text in [("name", name), ("title", page.title)] + [("alias", a) for a in pg.aliases_of(page)]:
            key = _name_key(text)
            if key:
                by_key.setdefault(key, {}).setdefault(name, (how, text))
    pairs: Dict[Tuple[str, str], Tuple[str, str, str]] = {}
    for key in sorted(by_key):
        owners = by_key[key]
        names = sorted(owners)
        for i, first in enumerate(names):
            for second in names[i + 1:]:
                if (first, second) in pairs:
                    continue
                if owners[first][0] == "name" and owners[second][0] == "name":
                    continue
                if (
                    _name_key(_superseded_by(all_pages[first])) == _name_key(second)
                    or _name_key(_superseded_by(all_pages[second])) == _name_key(first)
                ):
                    continue
                matched = owners[first][1] if owners[first][0] != "name" else owners[second][1]
                pairs[(first, second)] = (matched, owners[first][0], owners[second][0])
    return [
        (first, second, text, how_first, how_second)
        for (first, second), (text, how_first, how_second) in sorted(pairs.items())
    ]


def _duplicate_warnings(memory: Path, page_files: Dict[str, Path], all_pages: Dict[str, pg.Page]) -> List[str]:
    out: List[str] = []
    folder_name = layout.pages_dir(memory).name
    for first, second, text, how_first, how_second in possible_duplicates(all_pages):
        rel_first = page_files[first].relative_to(memory).as_posix() if first in page_files else "%s/%s.md" % (folder_name, first)
        rel_second = page_files[second].relative_to(memory).as_posix() if second in page_files else "%s/%s.md" % (folder_name, second)
        if how_first == how_second:
            why = "both use '%s' as %s" % (text, "title" if how_first == "title" else "alias")
        else:
            why = "'%s' is %s of one and %s of the other" % (text, _HOW_LABEL[how_first], _HOW_LABEL[how_second])
        out.append(
            "%s: might duplicate %s because %s; consider merging them if they cover the same topic"
            % (rel_first, rel_second, why)
        )
    return out


def check(memory: Path, today: Optional[date] = None) -> Health:
    memory = Path(memory)
    result = Health()
    pages_folder = layout.pages_dir(memory)
    page_files: Dict[str, Path] = {}
    for folder in (memory / layout.LEGACY_PAGES_DIR, memory / layout.PAGES_DIR):
        if folder.is_dir():
            for p in sorted(folder.glob("*.md")):
                if p.is_file():
                    page_files[p.stem] = p
    result.pages = len(page_files)
    result.missing_log = not layout.log_path(memory).is_file()

    idx_path = layout.index_path(memory)
    indexed = set()
    if idx_path.is_file():
        indexed = {n.strip() for n in _LINK_RE.findall(_without_code(idx_path.read_text(encoding="utf-8")))}
    result.missing_pages = sorted(n for n in indexed if n not in page_files)
    result.unindexed = sorted(n for n in page_files if n not in indexed)

    root_docs = [
        layout.rules_path(memory),
        idx_path,
        layout.log_path(memory),
        layout.sources_path(memory),
    ]
    seen_paths = set()
    all_files: List[Path] = []
    for path in list(page_files.values()) + [d for d in root_docs if d.is_file()]:
        if path not in seen_paths:
            seen_paths.add(path)
            all_files.append(path)

    for path in all_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(memory).as_posix()
        is_page = path.parent.name in (layout.PAGES_DIR, layout.LEGACY_PAGES_DIR, pages_folder.name)
        if is_page:
            result.bytes += len(text.encode("utf-8"))
            fields = raw_header(text)
            missing = [k for k in REQUIRED_KEYS if not fields.get(k)]
            if missing:
                result.headers.append("%s: missing %s" % (rel, ", ".join(missing)))
            for target in sorted({e.strip() for e in _LINK_RE.findall(_without_code(text))}):
                if target not in page_files:
                    result.broken_links.append("%s → [[%s]]" % (rel, target))
        for line_no, line in enumerate(text.splitlines(), 1):
            cleaned_line = line.replace(REDACTED, "").replace(LEGACY_REDACTED, "")
            kind = secret_kind(cleaned_line)
            if kind:
                result.secrets.append("%s, line %d: looks like %s" % (rel, line_no, kind))
    loaded_pages = {name: pg.read(path) for name, path in page_files.items()}
    result.warnings = _warnings(memory, page_files, today or date.today())
    result.warnings += _duplicate_warnings(memory, page_files, loaded_pages)
    return result
