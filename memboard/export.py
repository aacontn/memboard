"""Export a Memboard memory into formats native to agents where the folder cannot be plugged directly.

Supports three formats:
- `instructions`: `<AGENTS|GEMINI|...>.md` containing `Always read` pages inline + summarized index of `Other` pages + `pages/`
- `single-file`: consolidated `memory.md` for chat assistants that accept one upload
- `claude-memory`: Claude Code auto-memory layout (`MEMORY.md` + `<page>.md` files)

Read-only with respect to the memory; writes only to a fresh or marker-owned output folder.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Tuple

from . import instructions, layout, redact
from .page import ALWAYS_READ, Index, Page, aliases_of, pages, read_index

FORMATS: Dict[str, str] = {
    "instructions": "An instruction file (`AGENTS.md`, `GEMINI.md`, etc.) with `Always read` inline plus summaries and `pages/` alongside it.",
    "single-file": "The entire memory flattened into a single `memory.md` file for upload-based chat tools.",
    "claude-memory": "Claude Code auto-memory structure: `MEMORY.md` index plus individual page files.",
}
LEGACY_FORMATS = {
    "instrucciones": "instructions",
    "un-archivo": "single-file",
    "claude-memoria": "claude-memory",
}

MARKER = ".memboard-exported"
LEGACY_MARKER = ".memboard-exportado"
BANNER = (
    "Exported snapshot generated on %s. The Memboard folder remains the source of truth; "
    "this export does not update automatically."
)
UNINDEXED_SECTION = "Other pages"
SUPERSEDED_NOTICE = "This page has been superseded by %s."

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_H1_RE = re.compile(r"^#\s+")
_HEADING_RE = re.compile(r"^(#{1,6})(?=\s|$)")
_LINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")


@dataclass
class ExportResult:
    ok: bool
    message: str
    files: List[str] = field(default_factory=list)
    bytes: int = 0
    warnings: List[str] = field(default_factory=list)


def _fail(msg: str) -> ExportResult:
    return ExportResult(False, msg)


def _specs(specs: Optional[List[dict]]) -> List[dict]:
    return instructions.catalog() if specs is None else specs


def for_agent(agent: str, specs: Optional[List[dict]] = None) -> Optional[dict]:
    for spec in _specs(specs):
        if spec.get("id") == agent:
            cfg = spec.get("export") or spec.get("exportar")
            return dict(cfg) if isinstance(cfg, dict) else None
    return None


def _size_label(n: int) -> str:
    if n < 1024:
        return "%d bytes" % n
    if n < 1024 * 1024:
        return "%.1f KB" % (n / 1024)
    return "%.1f MB" % (n / 1024 / 1024)


def _page_count(n: int) -> str:
    return "1 page" if n == 1 else "%d pages" % n


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _superseded_by(page: Page) -> str:
    return page.superseded_by.strip()


def _superseded_notice(page: Page, all_pages: Dict[str, Page]) -> str:
    new_name = _superseded_by(page)
    if not new_name:
        return ""
    return SUPERSEDED_NOTICE % (all_pages[new_name].title if new_name in all_pages else new_name)


def _outside_code(text: str, transform: Callable[[str], str]) -> str:
    lines, inside = [], False
    for line in text.split("\n"):
        if _FENCE_RE.match(line):
            inside = not inside
        elif not inside:
            segs = line.split("`")
            for idx in range(0, len(segs), 2):
                segs[idx] = transform(segs[idx])
            line = "`".join(segs)
        lines.append(line)
    return "\n".join(lines)


def _replace_links(text: str, all_pages: Dict[str, Page]) -> str:
    def repl(match) -> str:
        name = match.group(1).strip()
        return all_pages[name].title if name in all_pages else name
    return _outside_code(text, lambda part: _LINK_RE.sub(repl, part))


def _body_without_h1(body: str, shift: int) -> str:
    out, inside, dropped_h1 = [], False, False
    for line in body.splitlines():
        if _FENCE_RE.match(line):
            inside = not inside
        elif not inside:
            if not dropped_h1 and _H1_RE.match(line):
                dropped_h1 = True
                continue
            head = _HEADING_RE.match(line)
            if head and shift:
                line = "#" * min(6, len(head.group(1)) + shift) + line[len(head.group(1)):]
        out.append(line)
    return "\n".join(out).strip("\n")


def _as_section(page: Page, level: int, include_summary: bool, notice: str = "") -> str:
    parts = ["#" * level + " " + page.title]
    if include_summary and _one_line(page.summary):
        parts.append(_one_line(page.summary))
    if notice:
        parts.append(notice)
    rest = _body_without_h1(page.body, level - 1)
    if rest:
        parts.append(rest)
    return "\n\n".join(parts)


def _ordered_sections(idx: Index, all_pages: Dict[str, Page]) -> List[Tuple[str, List[str]]]:
    from . import page as pg
    out: List[Tuple[str, List[str]]] = []
    seen = set()
    for title, lines in idx.sections:
        names = []
        for name in Index(sections=[(title, lines)]).names():
            if name in all_pages and name not in seen:
                seen.add(name)
                names.append(name)
        if not names:
            continue
        for existing_title, existing_names in out:
            if pg._same_section(existing_title, title):
                existing_names.extend(names)
                break
        else:
            out.append((ALWAYS_READ if pg.is_always_read(title) else title, names))
    out.sort(key=lambda pair: 0 if pg.is_always_read(pair[0]) else 1)
    unlisted = sorted(n for n in all_pages if n not in seen)
    if unlisted:
        out.append((UNINDEXED_SECTION, unlisted))
    return out


def _read_raw_page(memory: Path, name: str) -> str:
    return (layout.pages_dir(memory) / (name + ".md")).read_text(encoding="utf-8", errors="replace")


def _redacted_size(text: str) -> int:
    return len(redact.redact(text)[0].encode("utf-8"))


# --- Formats ---

Built = Tuple[Dict[str, str], List[str], Optional[str]]


def _list_line(page: Page) -> str:
    line = "- **%s** (`pages/%s.md`)" % (page.title, page.name)
    if _one_line(page.summary):
        line += " — " + _one_line(page.summary)
    alt = aliases_of(page)
    if alt:
        line += " (also: %s)" % ", ".join(alt)
    return line + "".join(" · " + str(loc) for loc in page.locations)


def _build_instructions(memory: Path, all_pages: Dict[str, Page], sections: List[Tuple[str, List[str]]],
                        day: str, filename: str, max_bytes: Optional[int], who: str) -> Built:
    from . import page as pg
    always = [n for title, names in sections if pg.is_always_read(title)
              for n in names if not _superseded_by(all_pages[n])]
    header = [
        "# Memory",
        BANNER % day,
        "Full pages live under `pages/` next to this file; wiki-links `[[name]]` refer to `pages/name.md`.",
    ]
    if always:
        header.append("## " + ALWAYS_READ)
        header += [_as_section(all_pages[n], 3, False) for n in always]

    blocks: List[Tuple[str, int]] = []
    for title, names in sections:
        if pg.is_always_read(title):
            continue
        live = [n for n in names if not _superseded_by(all_pages[n])]
        if live:
            blocks.append(("### %s\n\n%s" % (title, "\n".join(_list_line(all_pages[n]) for n in live)), len(live)))

    def assemble(count: int) -> Tuple[str, int]:
        parts = list(header)
        omitted = sum(c for _, c in blocks[count:])
        if blocks:
            parts.append("## Rest of memory")
            parts.append("One line per page describing what it covers and where it applies. Open as needed.")
            parts += [txt for txt, _ in blocks[:count]]
        if omitted:
            parts.append("Due to size limits, %s were omitted from this list; all files remain in `pages/`." % _page_count(omitted))
        return "\n\n".join(parts) + "\n", omitted

    text, omitted = "", 0
    for count in range(len(blocks), -1, -1):
        text, omitted = assemble(count)
        if max_bytes is None or _redacted_size(text) <= max_bytes:
            break
    else:
        return {}, [], (
            "'%s' pages alone take %s, exceeding %s's limit of %s; nothing written."
            % (ALWAYS_READ, _size_label(_redacted_size(text)), who or "this agent", _size_label(max_bytes or 0))
        )

    warnings = []
    if omitted:
        warnings.append("Due to the %s limit, %s omitted from the index list (still copied into `pages/`)." % (
            _size_label(max_bytes or 0), _page_count(omitted)))
    files = {filename: text}
    for name in sorted(all_pages):
        files["pages/%s.md" % name] = _read_raw_page(memory, name)
    return files, warnings, None


def _flat_order(sections: List[Tuple[str, List[str]]]) -> List[str]:
    return [n for _, names in sections for n in names]


def _build_single_file(all_pages: Dict[str, Page], sections: List[Tuple[str, List[str]]], day: str) -> Built:
    parts = ["# Memory", BANNER % day]
    for name in _flat_order(sections):
        parts.append(_as_section(all_pages[name], 2, True, _superseded_notice(all_pages[name], all_pages)))
    text = _replace_links("\n\n".join(parts) + "\n", all_pages)
    return {"memory.md": text}, [], None


def _yaml_scalar(text: str) -> str:
    if not text or text[0] in "-?:,[]{}#&*!|>'\"%@`" or ": " in text or " #" in text or text.endswith(":"):
        return json.dumps(text, ensure_ascii=False)
    return text


def _build_claude_memory(all_pages: Dict[str, Page], sections: List[Tuple[str, List[str]]], day: str) -> Built:
    from . import page as pg
    intro = BANNER % day
    if any(pg.is_always_read(t) for t, _ in sections):
        intro += " Read '%s' pages at the start of any task." % ALWAYS_READ
    lines = ["# Memory", "", intro]
    for title, names in sections:
        lines += ["", "## " + title if not title.startswith("#") else title, ""]
        for name in names:
            p = all_pages[name]
            row = "- [%s](%s.md)" % (p.title, name)
            if _one_line(p.summary):
                row += " — " + _one_line(p.summary)
            lines.append(row)
    files = {"MEMORY.md": "\n".join(lines) + "\n"}
    for name in _flat_order(sections):
        p = all_pages[name]
        body = p.body.strip("\n")
        notice = _superseded_notice(p, all_pages)
        if notice:
            body = notice + "\n\n" + body
        files[name + ".md"] = (
            "---\nname: %s\ndescription: %s\nmetadata:\n  type: reference\n---\n\n%s\n"
            % (name, _yaml_scalar(_one_line(p.summary) or p.title), body)
        )
    return files, [], None


# --- Output directory safety ---

def _real(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


def _is_inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _check_destination(memory: Path, output: Path, specs: List[dict], home: Path,
                       env: Dict[str, str]) -> Optional[str]:
    real_out, real_mem = _real(output), _real(memory)
    if _is_inside(real_out, real_mem):
        return "Output cannot be the memory folder or inside it; choose another path."
    if _is_inside(real_mem, real_out):
        return "Output folder contains the memory itself; choose another path."
    for spec in specs:
        for sig in spec.get("signals", []):
            dir_path = instructions._expand(sig, home, env)
            if not dir_path.is_absolute():
                continue
            if _is_inside(real_out, _real(dir_path)):
                return "%s is %s's config directory; export writes a standalone folder instead of installing." % (
                    output, spec.get("name", spec.get("id", "an agent")))
    return None


def _read_marker(path: Path) -> List[str]:
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return [ln.strip() for ln in lines[1:] if ln.strip()]


def _safe_child(output: Path, rel: str) -> Optional[Path]:
    parts = PurePosixPath(rel).parts
    if not rel or rel in (MARKER, LEGACY_MARKER) or rel.startswith("/") or "\\" in rel or ":" in rel or ".." in parts:
        return None
    return output.joinpath(*parts)


def _prune_previous(output: Path, prev: List[str]) -> None:
    for rel in prev:
        target = _safe_child(output, rel)
        if target is None or not (target.is_file() or target.is_symlink()):
            continue
        target.unlink()
        parent = target.parent
        while parent != output and output in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def export_memory(memory: Path, output: Path, fmt: Optional[str] = None, agent: Optional[str] = None,
                  home: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
                  now: Optional[datetime] = None, specs: Optional[List[dict]] = None) -> ExportResult:
    """Export `memory` into `output` using `fmt` or the format associated with `agent`."""
    memory, output = Path(memory), Path(output)
    home = Path(home) if home else Path.home()
    env = dict(os.environ) if env is None else env
    now = now or datetime.now()
    specs = _specs(specs)
    formats_list = ", ".join(FORMATS)
    exportable_agents = [s["id"] for s in specs if isinstance(s.get("export"), dict)]

    filename, max_bytes, who = "AGENTS.md", None, ""
    if agent is not None:
        spec = next((s for s in specs if s.get("id") == agent), None)
        if spec is None:
            return _fail("Unknown agent '%s'. Available: %s." % (agent, ", ".join(s.get("id", "?") for s in specs)))
        cfg = for_agent(agent, specs)
        who = spec.get("name", agent)
        if not cfg:
            return _fail("No export profile defined for %s. Supported agents: %s." % (
                who, ", ".join(exportable_agents) or "none"))
        fmt = fmt or cfg.get("format") or cfg.get("formato")
        filename = cfg.get("file") or cfg.get("archivo") or filename
        max_bytes = cfg.get("max_bytes") or cfg.get("tope_bytes")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int):
            max_bytes = None
    if fmt is None:
        return _fail("Specify `--format` or `--agent`. Formats: %s. Agents: %s." % (
            formats_list, ", ".join(exportable_agents) or "none"))
    fmt = LEGACY_FORMATS.get(fmt, fmt)
    if fmt not in FORMATS:
        return _fail("Unknown format '%s'. Available: %s." % (fmt, formats_list))
    if Path(filename).name != filename or filename in (".", "..", MARKER, LEGACY_MARKER, "pages", "paginas"):
        return _fail("Invalid export filename for %s: '%s'." % (who or "agent", filename))

    if not memory.is_dir() or not (layout.pages_dir(memory).is_dir() or layout.index_path(memory).is_file()):
        return _fail("Not a memory folder: %s." % memory)
    dest_err = _check_destination(memory, output, specs, home, env)
    if dest_err:
        return _fail(dest_err)

    prev_files: List[str] = []
    marker_file = output / MARKER if (output / MARKER).is_file() else output / LEGACY_MARKER
    if output.exists() or output.is_symlink():
        if not output.is_dir():
            return _fail("%s already exists and is not a directory." % output)
        if marker_file.is_file():
            prev_files = _read_marker(marker_file)
        elif any(output.iterdir()):
            return _fail("%s is not empty. Choose an empty or nonexistent directory." % output)

    all_pages = pages(memory)
    sections = _ordered_sections(read_index(memory), all_pages)
    day = now.strftime("%Y-%m-%d")
    if fmt == "instructions":
        built, warnings, err = _build_instructions(memory, all_pages, sections, day, filename, max_bytes, who)
    elif fmt == "single-file":
        built, warnings, err = _build_single_file(all_pages, sections, day)
    else:
        built, warnings, err = _build_claude_memory(all_pages, sections, day)
    if err:
        return _fail(err)

    ready: Dict[str, bytes] = {}
    redacted_types: List[str] = []
    for rel, txt in built.items():
        cleaned, found = redact.redact(txt.replace("\r\n", "\n").replace("\r", "\n"))
        redacted_types += found
        ready[rel] = cleaned.encode("utf-8")

    owned = set(prev_files)
    for rel in ready:
        dest = output.joinpath(*rel.split("/"))
        if (dest.exists() or dest.is_symlink()) and rel not in owned:
            return _fail("File `%s` already exists in `%s` outside previous export; nothing overwritten." % (rel, output))

    try:
        output.mkdir(parents=True, exist_ok=True)
        _prune_previous(output, prev_files)
        for rel, payload in ready.items():
            dest = output.joinpath(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(payload)
        if (output / LEGACY_MARKER).is_file() and (output / LEGACY_MARKER) != (output / MARKER):
            (output / LEGACY_MARKER).unlink()
        header = "memboard export · %s · %s\n" % (fmt, now.strftime("%Y-%m-%d %H:%M"))
        (output / MARKER).write_bytes((header + "".join(r + "\n" for r in ready)).encode("utf-8"))
    except OSError as os_err:
        return _fail("Could not write to %s: %s." % (output, os_err.strerror or os_err))

    if redacted_types:
        unique_types = []
        for k in redacted_types:
            if k not in unique_types:
                unique_types.append(k)
        warnings.append("Redacted secret-like content (%s); raw values omitted from export." % ", ".join(unique_types))

    total = sum(len(b) for b in ready.values())
    main_file = next(iter(ready))
    if fmt == "instructions":
        extra_count = len(ready) - 1
        msg = "Exported to %s: %s (%s)" % (output, main_file, _size_label(len(ready[main_file])))
        msg += " plus %s in pages/." % _page_count(extra_count) if extra_count else "."
    elif fmt == "single-file":
        msg = "Exported to %s: memory.md (%s)." % (output, _size_label(total))
    else:
        msg = "Exported to %s: MEMORY.md and %s (%s total)." % (output, _page_count(len(ready) - 1), _size_label(total))
    return ExportResult(True, msg, files=list(ready), bytes=total, warnings=warnings)
