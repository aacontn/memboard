"""Shared foundation for reading and composing pages and the memory index.

Does not touch disk when composing; writing is handled exclusively by `guard.py`.
On read, legacy Spanish frontmatter keys (`resumen`, `actualizado`, `firmas`, `lugares`, `alias`,
`vencida-por`) and Spanish index section headings (`## Leer siempre`, `## Lo demás`) are transparently
accepted and normalized so pre-OSS memories keep working without migration.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from . import layout

Value = Union[str, List[str]]

KEYS = ("summary", "updated", "authors", "locations", "aliases", "superseded-by")
INLINE_KEYS = ("authors", "aliases")   # lists serialized inline: [a, b]
LEGACY_KEYS: Dict[str, str] = {
    "resumen": "summary",
    "actualizado": "updated",
    "firmas": "authors",
    "lugares": "locations",
    "alias": "aliases",
    "vencida-por": "superseded-by",
}

ALWAYS_READ = "Always read"
OTHER_SECTION = "Other"
_LEGACY_ALWAYS_READ = "leer siempre"
_LEGACY_OTHER = "lo demas"

_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FIELD_RE = re.compile(r"^([A-Za-zñ][\w-]*):\s*(.*)$")
_ITEM_RE = re.compile(r"^\s+-\s+(.*)$")
_LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_TITLE_RE = re.compile(r"^#\s+(.*?)\s*#*\s*$")
_SECTION_RE = re.compile(r"^##\s+(.*?)\s*#*\s*$")
_INDEX_LINE_RE = re.compile(r"^-\s+\[\[([^\]|#]+)\]\]\s*(?:—|-)?\s*(.*)$")


def normalize(text: str) -> str:
    """Lowercase and strip diacritics for case/accent-insensitive comparison and search."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in decomposed if unicodedata.category(c) != "Mn")


def is_always_read(section: Optional[str]) -> bool:
    """True if `section` is `Always read` or legacy `Leer siempre`."""
    if not section:
        return False
    return normalize(section.strip()) in ("always read", _LEGACY_ALWAYS_READ)


def is_other_section(section: Optional[str]) -> bool:
    """True if `section` is `Other` or legacy `Lo demás`."""
    if not section:
        return False
    return normalize(section.strip()) in ("other", _LEGACY_OTHER)


def _same_section(a: str, b: str) -> bool:
    if is_always_read(a) and is_always_read(b):
        return True
    if is_other_section(a) and is_other_section(b):
        return True
    return normalize(a) == normalize(b)


def canonical_key(key: str) -> str:
    """Map legacy Spanish frontmatter keys to canonical English keys."""
    return LEGACY_KEYS.get(key.strip().lower(), key)


@dataclass
class Page:
    name: str
    fields: Dict[str, Value] = field(default_factory=dict)   # frontmatter fields in order
    body: str = ""                                           # everything after the frontmatter

    def __post_init__(self) -> None:
        if any(k.lower() in LEGACY_KEYS for k in self.fields):
            normalized: Dict[str, Value] = {}
            for k, v in self.fields.items():
                ck = canonical_key(k)
                if ck not in normalized or k == ck:
                    normalized[ck] = v
            self.fields = normalized

    @property
    def summary(self) -> str:
        return str(self.fields.get("summary", ""))

    @property
    def updated(self) -> str:
        return str(self.fields.get("updated", ""))

    @property
    def superseded_by(self) -> str:
        return str(self.fields.get("superseded-by", ""))

    @property
    def authors(self) -> List[str]:
        val = self.fields.get("authors", [])
        return list(val) if isinstance(val, list) else [val] if val else []

    @property
    def locations(self) -> List[str]:
        val = self.fields.get("locations", [])
        return list(val) if isinstance(val, list) else [val] if val else []

    @property
    def title(self) -> str:
        for line in strip_code(self.body).splitlines():
            matched = _TITLE_RE.match(line)
            if matched:
                return matched.group(1)
        return self.name


def valid_name(name: str) -> bool:
    """Lowercase ASCII letters, digits, and hyphens: `how-we-work`, not `How We Work`."""
    return bool(_NAME_RE.match(name))


def aliases_of(page: Page) -> List[str]:
    """Alternate names of a page (`aliases: [Coni, spouse]`): trimmed, non-empty, deduplicated
    case/accent-insensitively, preserving order. Accepts a single string or comma-separated string too."""
    val = page.fields.get("aliases", [])
    if not val and "alias" in page.fields:
        val = page.fields.get("alias", [])
    raw_items = val if isinstance(val, list) else str(val).split(",")
    out: List[str] = []
    seen = set()
    for raw in raw_items:
        cleaned = " ".join(str(raw).strip().strip("\"'").split())
        key = normalize(cleaned)
        if cleaned and key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def strip_code(text: str) -> str:
    """Blank out fenced code blocks and inline code spans while preserving line numbers."""
    lines, inside = [], False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            inside = not inside
            lines.append("")
        else:
            lines.append("" if inside else _INLINE_CODE_RE.sub("", line))
    return "\n".join(lines)


def links(text: str) -> List[str]:
    """Unique `[[page-name]]` targets referenced outside code spans, in order of appearance."""
    seen: List[str] = []
    for name in _LINK_RE.findall(strip_code(text)):
        name = name.strip()
        if name and name not in seen:
            seen.append(name)
    return seen


def _parse_value(text: str) -> Value:
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        return [part.strip().strip("\"'") for part in text[1:-1].split(",") if part.strip()]
    return text


def split_frontmatter(text: str) -> Tuple[Dict[str, Value], str]:
    """Return `(fields, body)` with legacy Spanish keys normalized to English. Unclosed frontmatter is body."""
    lines = text.splitlines()
    raw_fields: List[Tuple[str, Value]] = []
    if not lines or lines[0].strip() != "---":
        return {}, text
    current_idx: Optional[int] = None
    for idx, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            fields: Dict[str, Value] = {}
            for raw_key, val in raw_fields:
                ck = canonical_key(raw_key)
                # Canonical English key wins if both English and Spanish appear in the same header.
                if ck not in fields or raw_key == ck:
                    fields[ck] = val
            return fields, "\n".join(lines[idx + 1:]).lstrip("\n")
        item = _ITEM_RE.match(line)
        field_match = _FIELD_RE.match(line)
        if item and current_idx is not None:
            key, prev = raw_fields[current_idx]
            raw_fields[current_idx] = (key, (prev if isinstance(prev, list) else []) + [item.group(1).strip()])
        elif field_match:
            key = field_match.group(1)
            val = _parse_value(field_match.group(2)) if field_match.group(2).strip() else []
            raw_fields.append((key, val))
            current_idx = len(raw_fields) - 1
    return {}, text


def read_text(name: str, text: str) -> Page:
    fields, body = split_frontmatter(text)
    return Page(name=name, fields=fields, body=body)


def read(path: Path) -> Page:
    return read_text(path.stem, path.read_text(encoding="utf-8", errors="replace"))


def compose(page: Page) -> str:
    """Serialize `page` to Markdown with canonical YAML frontmatter keys in standard order."""
    ordered = [k for k in KEYS if k in page.fields] + [k for k in page.fields if k not in KEYS]
    lines = ["---"]
    for key in ordered:
        val = page.fields[key]
        if isinstance(val, list):
            if not val:
                continue
            if key in INLINE_KEYS:
                lines.append("%s: [%s]" % (key, ", ".join(val)))
            else:
                lines.append("%s:" % key)
                lines += ["  - " + elem for elem in val]
        elif val != "":
            lines.append("%s: %s" % (key, " ".join(str(val).split())))
    lines += ["---", "", page.body.strip("\n"), ""]
    return "\n".join(lines)


def pages(memory: Path) -> Dict[str, Page]:
    """Load all pages of `memory` by slug, supporting both `pages/` and legacy `paginas/`."""
    memory = Path(memory)
    result: Dict[str, Page] = {}
    for folder in (memory / layout.LEGACY_PAGES_DIR, memory / layout.PAGES_DIR):
        if folder.is_dir():
            for path in sorted(folder.glob("*.md")):
                if path.is_file():
                    result[path.stem] = read(path)
    return result


# --- The index ---

@dataclass
class Index:
    """Parsed `index.md` split into header lines and `(section_title, lines)` pairs."""
    header: List[str] = field(default_factory=list)
    sections: List[Tuple[str, List[str]]] = field(default_factory=list)

    def locate(self, name: str) -> Optional[Tuple[int, int]]:
        for s_idx, (_, lines) in enumerate(self.sections):
            for l_idx, line in enumerate(lines):
                matched = _INDEX_LINE_RE.match(line)
                if matched and matched.group(1).strip() == name:
                    return s_idx, l_idx
        return None

    def names(self, section: Optional[str] = None) -> List[str]:
        out: List[str] = []
        for title, lines in self.sections:
            if section is not None and not _same_section(title, section):
                continue
            for line in lines:
                matched = _INDEX_LINE_RE.match(line)
                if matched:
                    out.append(matched.group(1).strip())
        return out

    def section_of(self, name: str) -> Optional[str]:
        pos = self.locate(name)
        return self.sections[pos[0]][0] if pos else None


def read_index_text(text: str) -> Index:
    index = Index()
    inside = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            inside = not inside
        sec = None if inside else _SECTION_RE.match(line)
        if sec:
            index.sections.append((sec.group(1), []))
        elif index.sections:
            index.sections[-1][1].append(line)
        else:
            index.header.append(line)
    return index


def read_index(memory: Path) -> Index:
    path = layout.index_path(Path(memory))
    default = "# Índice\n" if path.name == layout.LEGACY_INDEX_FILE else "# Index\n"
    return read_index_text(path.read_text(encoding="utf-8") if path.is_file() else default)


def index_line(page: Page) -> str:
    line = "- [[%s]] — %s" % (page.name, page.summary)
    return line + "".join(" · " + loc for loc in page.locations)


def put_in_index(index: Index, page: Page, section: Optional[str] = None) -> None:
    """Update `page`'s entry in `index`, or append it to `section` (defaulting to `Other`)."""
    pos = index.locate(page.name)
    if pos and (section is None or _same_section(index.sections[pos[0]][0], section)):
        index.sections[pos[0]][1][pos[1]] = index_line(page)
        return
    if pos:
        del index.sections[pos[0]][1][pos[1]]
    target = section or OTHER_SECTION
    for title, lines in index.sections:
        if _same_section(title, target):
            while lines and not lines[-1].strip():
                lines.pop()
            if lines and not _INDEX_LINE_RE.match(lines[-1]):
                lines.append("")
            lines += [index_line(page), ""]
            return
    index.sections.append((target, ["", index_line(page), ""]))


def remove_from_index(index: Index, name: str) -> bool:
    pos = index.locate(name)
    if not pos:
        return False
    title, lines = index.sections[pos[0]]
    del lines[pos[1]]
    if is_other_section(title) and not any(line.strip() for line in lines):
        del index.sections[pos[0]]
    return True


def compose_index(index: Index) -> str:
    lines = list(index.header)
    for title, body in index.sections:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("## " + title)
        lines += body
    return "\n".join(lines).rstrip("\n") + "\n"
