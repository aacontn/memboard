"""Safely shorten an instruction file whose sections are already preserved in memory.

Inspecting and preparing are read-only with respect to the instruction file (staging the draft under
`.local/shorten/` or legacy `.equipo/acortar/`). Applying and undoing verify `sources.md` digests,
keep a full backup, update `sources.md`, and record history.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import guard, layout, paths, plug, sources
from .instructions import AgentLoad, AgentState, read_file, scan

IN_MEMORY = "in-memory"
SKIPPED = "skipped"
CHANGED = "changed"
UNREAD = "unread"

STATUS_TEXT = {
    IN_MEMORY: "already in memory",
    SKIPPED: "skipped",
    CHANGED: "changed since last read",
    UNREAD: "unread",
}

SHORTEN_DIR = "shorten"
REGISTRY = "shortened.json"
FINAL_SECTION = "Everything else is in memory"
REMOVED_SECTION = "Removed"
REMOVED_NOTE = (
    "Sections intentionally moved out of an instruction file when shortening (`memboard shorten`). "
    "Each line preserves its original digest, target memory pages, and removal date."
)

_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_H2_RE = re.compile(r"^##\s+(.*?)\s*#*\s*$")


# --- Helpers ---

def _kb(n: int) -> str:
    return "%.1f KB" % (n / 1024)


def _display_path(path: Path, home: Path) -> str:
    for base in (home, home.resolve()):
        try:
            return "~/" + path.relative_to(base).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def _from_display(written: str, home: Path) -> Path:
    written = written.strip().strip("\"'")
    if written == "~":
        return home
    return home / written[2:] if written.startswith("~/") else Path(written)


def _save_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".memboard-tmp")
    tmp.write_bytes(payload)
    if path.exists():
        try:
            mode = path.stat().st_mode & 0o777
            if os.name != "nt":
                os.chmod(str(tmp), mode)
        except OSError:
            pass
    os.replace(str(tmp), str(path))


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _count_lines(text: str) -> int:
    return text.count("\n") + (0 if text.endswith("\n") or not text else 1)


def _parts(text: str) -> List[Tuple[str, List[str]]]:
    parts: List[Tuple[str, List[str]]] = [(sources.INTRO, [])]
    inside = False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            inside = not inside
        matched = None if inside else _H2_RE.match(line)
        if matched:
            parts.append((matched.group(1), []))
        parts[-1][1].append(line)
    return [(title, lines) for title, lines in parts if "\n".join(lines).strip()]


def _digests(text: str) -> Set[Tuple[str, str]]:
    return {(t, sources.digest("\n".join(lines))) for t, lines in _parts(text)}


def _without_block(text: str) -> str:
    parts = plug.split_block(text)
    return parts[0] + parts[2] if parts else text


# --- Inspect ---

@dataclass
class SectionStatus:
    title: str
    digest: str
    bytes: int
    status: str
    pages: List[str] = field(default_factory=list)
    note: str = ""


@dataclass
class Reader:
    name: str
    personal: bool
    load: int
    max_bytes: Optional[int] = None
    max_file_bytes: Optional[int] = None
    recommended_lines: Optional[int] = None


@dataclass
class Inspection:
    memory: Path
    file: Optional[Path] = None
    display_path: str = ""
    prefix: Optional[str] = None
    block: str = ""
    text: str = ""
    bytes: int = 0
    lines: int = 0
    sections: List[SectionStatus] = field(default_factory=list)
    readers: List[Reader] = field(default_factory=list)
    error: str = ""

    @property
    def removable(self) -> List[SectionStatus]:
        return [s for s in self.sections if s.status == IN_MEMORY]

    @property
    def in_memory(self) -> int:
        return sum(s.bytes for s in self.removable)


def _section_prefix(memory: Path, real: Path, home: Path) -> Optional[str]:
    for loc in sources.read_registry(memory).locations:
        if not loc.endswith("#"):
            continue
        target = sources._resolve_path(loc[:-1], home, memory)
        if _same_path(target, real):
            return sources._display_path(target, home, memory)
    return None


def _section_statuses(memory: Path, prefix: Optional[str], text: str) -> List[SectionStatus]:
    registry = sources.read_registry(memory) if prefix else sources.SourceRegistry()
    by_source: Dict[str, List[sources.SourceEntry]] = {}
    for entry in registry.entries:
        by_source.setdefault(entry.source, []).append(entry)
    existing = {p.stem for p in layout.pages_dir(memory).glob("*.md") if p.is_file()}
    out: List[SectionStatus] = []
    for title, lines in _parts(text):
        body = "\n".join(lines)
        sec = SectionStatus(title, sources.digest(body), len(body.encode("utf-8")) + 1, UNREAD)
        sec_entries = list(by_source.get("%s#%s" % (prefix, title), [])) if prefix else []
        if prefix and title in (sources.INTRO, sources.LEGACY_INTRO):
            alt = sources.LEGACY_INTRO if title == sources.INTRO else sources.INTRO
            sec_entries += by_source.get("%s#%s" % (prefix, alt), [])
        matching = [e for e in sec_entries if e.digest == sec.digest]
        if matching:
            entry = matching[-1]
            sec.pages = entry.pages()
            missing = [p for p in sec.pages if p not in existing]
            if entry.is_skipped():
                sec.status = SKIPPED
            elif sec.pages and not missing:
                sec.status = IN_MEMORY
            else:
                sec.note = (
                    "entry names missing pages: %s" % ", ".join("`%s`" % p for p in missing)
                    if missing else "entry does not list target pages"
                )
        elif sec_entries:
            sec.status = CHANGED
            sec.pages = sec_entries[-1].pages()
            if all(not e.digest for e in sec_entries):
                sec.note = "entry has no digest yet (run `memboard sources --stamp`)"
        out.append(sec)
    return out


def _readers(real: Path, home: Path, env: Dict[str, str], specs: Optional[List[dict]]) -> List[Reader]:
    def collect(result, loads: List[Tuple[AgentState, AgentLoad]], personal: bool) -> List[Reader]:
        by_id = {s["id"]: s for s in result.specs}
        out = []
        for agent, load in loads:
            if any(f.real and _same_path(Path(f.real), real) for f in load.files):
                out.append(Reader(
                    agent.name, personal, load.bytes, agent.max_bytes, agent.max_file_bytes,
                    by_id.get(agent.id, {}).get("recommended_lines"),
                ))
        return out

    res = scan(home=home, env=env, specs=specs)
    present = [a for a in res.agents if a.installed]
    readers = collect(res, [(a, a.personal) for a in present], True)
    if readers:
        return readers
    res = scan(home=home, folders=[real.parent], env=env, specs=specs)
    present = [a for a in res.agents if a.installed]
    proj = next((p for p in res.projects if _same_path(Path(p.path), real.parent)), None)
    if proj is None:
        return []
    return collect(res, [(a, proj.loads[a.id]) for a in present if a.id in proj.loads], False)


def choose_file(memory: Path, home: Path, env: Dict[str, str], file_arg: Optional[str] = None,
                specs: Optional[List[dict]] = None) -> Tuple[Optional[Path], str]:
    """Select the real instruction file to inspect/shorten, or `(None, error_message)`."""
    if file_arg:
        candidate = Path(file_arg).expanduser()
        if not candidate.is_file():
            return None, "File does not exist: %s." % file_arg
        real = candidate.resolve()
        info = read_file(real, home)
        if info.pointer_only:
            return None, "`%s` only imports %s. Shorten the imported file instead." % (
                _display_path(real, home),
                " and ".join("`%s`" % _display_path(Path(i), home) for i in info.imports),
            )
        plugged = plug.plugged_memory(real)
        if not plugged or not _same_path(_from_display(plugged, home), memory):
            return None, (
                "`%s` is not plugged into this memory. Run `memboard start --apply` first so agents read from memory."
                % _display_path(real, home)
            )
        return real, ""
    from .start import _target_file
    found: List[Path] = []
    for agent in scan(home=home, env=env, specs=specs).agents:
        if not agent.installed:
            continue
        personal = _target_file(agent.personal)
        if personal is None or any(_same_path(personal, prev) for prev in found):
            continue
        plugged = plug.plugged_memory(personal)
        if plugged and _same_path(_from_display(plugged, home), memory):
            found.append(personal)
    if not found:
        return None, (
            "No installed agent personal file is plugged into this memory. Run `memboard start --apply` or pass "
            "a file: `memboard shorten FILE`."
        )
    if len(found) > 1:
        return None, "Multiple plugged personal files found. Specify one:\n" + "\n".join(
            "  memboard shorten %s" % _display_path(f, home) for f in found
        )
    return found[0], ""


def inspect(memory: Path, file_path: Path, home: Path, env: Optional[Dict[str, str]] = None,
            specs: Optional[List[dict]] = None, with_readers: bool = True) -> Inspection:
    """Analyze every section of `file_path` against `sources.md`. Read-only."""
    env = dict(os.environ) if env is None else env
    out = Inspection(memory=memory)
    real = file_path.resolve()
    raw = real.read_bytes()
    text = raw.decode("utf-8", errors="replace")
    parts = plug.split_block(text)
    out.file, out.display_path = real, _display_path(real, home)
    out.block = parts[1] if parts else ""
    out.text = _without_block(text)
    out.bytes, out.lines = len(raw), _count_lines(text)
    out.prefix = _section_prefix(memory, real, home)
    out.sections = _section_statuses(memory, out.prefix, out.text)
    if with_readers:
        out.readers = _readers(real, home, env, specs)
    return out


def already_in_memory(file_path: Path, memory: Path, home: Path) -> Tuple[int, int]:
    try:
        insp = inspect(memory, file_path, home, with_readers=False)
    except (OSError, ValueError):
        return 0, 0
    return len(insp.removable), insp.in_memory


WORTH_WARNING = 4096


def worth_warning(bytes_in_memory: int) -> bool:
    return bytes_in_memory >= WORTH_WARNING


def plugged_memory_of(file_path: Path, home: Path) -> Optional[Path]:
    plugged = plug.plugged_memory(file_path)
    if not plugged:
        return None
    memory = _from_display(plugged, home)
    return memory if paths.is_memory(memory) else None


def limits_exceeded(reader: Reader, file_bytes: int, lines: int, prev_bytes: Optional[int] = None) -> List[str]:
    total_load = reader.load - (prev_bytes if prev_bytes is not None else file_bytes) + file_bytes
    warnings = []
    if reader.max_bytes and total_load > reader.max_bytes:
        warnings.append("loads up to %s total and this makes %s (%s truncated)" % (
            _kb(reader.max_bytes), _kb(total_load), _kb(total_load - reader.max_bytes)))
    if reader.max_file_bytes and file_bytes > reader.max_file_bytes:
        warnings.append("reads up to %s per file and this is %s (%s truncated)" % (
            _kb(reader.max_file_bytes), _kb(file_bytes), _kb(file_bytes - reader.max_file_bytes)))
    if reader.recommended_lines and lines > reader.recommended_lines:
        warnings.append("recommends under %d lines and this has %d" % (reader.recommended_lines, lines))
    return warnings


# --- Prepare ---

@dataclass
class Prepared:
    ok: bool
    message: str
    short: str = ""
    bytes: int = 0
    lines: int = 0
    removed: List[SectionStatus] = field(default_factory=list)
    kept: List[str] = field(default_factory=list)
    added: List[str] = field(default_factory=list)
    lost: List[SectionStatus] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    saved: Optional[Path] = None


def _auto_shorten(insp: Inspection) -> Optional[str]:
    by_sec = {(s.title, s.digest): s for s in insp.sections}
    kept: List[Tuple[str, List[str]]] = []
    removed: List[SectionStatus] = []
    for title, lines in _parts(insp.text):
        sec = by_sec[(title, sources.digest("\n".join(lines)))]
        if title not in (sources.INTRO, sources.LEGACY_INTRO) and sec.status == IN_MEMORY:
            removed.append(sec)
        else:
            kept.append((title, list(lines)))
    if not removed:
        return None
    bullets = ["- '%s': moved to %s." % (s.title, ", ".join("`%s`" % p for p in s.pages)) for s in removed]
    prev = next((lines for t, lines in kept if t in (FINAL_SECTION, "Lo demás está en la memoria")), None)
    if prev is not None:
        while prev and not prev[-1].strip():
            prev.pop()
        prev += bullets + [""]
    else:
        kept.append((FINAL_SECTION, [
            "## " + FINAL_SECTION, "",
            "Content previously in this file lives in the shared memory linked at the top: search there before "
            "asking. Record any new persistent rule in memory, not here.", "",
        ] + bullets))
    return "\n".join(line for _, lines in kept for line in lines).rstrip("\n") + "\n"


def _staged_path(memory: Path, display_path: str) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", Path(display_path).name.lower()).strip("-") or "file"
    return layout.local_shorten_dir(memory) / ("%s-%s.json" % (slug, sources.digest(display_path)[:8]))


def _validate_short(insp: Inspection, short: str) -> Prepared:
    p = Prepared(False, "", short=short)
    p.bytes = len((insp.block + short).encode("utf-8"))
    p.lines = _count_lines(insp.block + short)
    in_short = _digests(short)
    in_orig = {(s.title, s.digest) for s in insp.sections}
    for sec in insp.sections:
        if (sec.title, sec.digest) in in_short:
            p.kept.append(sec.title)
        else:
            p.removed.append(sec)
            if sec.status not in (IN_MEMORY, SKIPPED):
                p.lost.append(sec)
    for title, lines in _parts(short):
        if (title, sources.digest("\n".join(lines))) not in in_orig and title not in p.added:
            p.added.append(title)
    if insp.prefix is None:
        p.message = (
            "Nothing saved: `%s` is not tracked in `sources.md`, so none of its sections count as absorbed. "
            "Add `%s#` under 'Tracked locations', move content to pages, and record lines in 'Read'."
            % (insp.display_path, insp.display_path)
        )
        return p
    if p.lost:
        p.message = (
            "Nothing saved: these sections would be removed without being recorded as in memory or skipped:\n"
            + "\n".join("  - %s (%s)" % (s.title, STATUS_TEXT[s.status]) for s in p.lost)
        )
        return p
    from . import redact as _redact
    found_secrets = _redact.redact(short)[1]
    if found_secrets:
        p.message = "Nothing saved: draft contains secret-like text (%s)." % ", ".join(sorted(set(found_secrets)))
        return p
    if not short.strip():
        p.message = "Nothing saved: shortened draft has no content outside the memory block."
        return p
    if not p.removed and not p.added:
        p.message = "Nothing saved: shortened draft is identical to the current file."
        return p
    for reader in insp.readers:
        for warn in limits_exceeded(reader, p.bytes, p.lines, insp.bytes):
            p.warnings.append("%s %s." % (reader.name, warn))
    p.ok = True
    return p


def prepare(memory: Path, insp: Inspection, text: Optional[str] = None,
            now: Optional[datetime] = None) -> Prepared:
    """Stage a validated shortened draft under `.local/shorten/` without touching `insp.file`."""
    now = now or datetime.now()
    if text is None:
        short = _auto_shorten(insp)
        if short is None:
            return Prepared(False, "Nothing saved: no section is marked as already in memory.")
    else:
        short = _without_block(text.replace("\r\n", "\n"))
        short = short.rstrip("\n") + "\n" if short.strip() else ""
    p = _validate_short(insp, short)
    if not p.ok:
        return p
    if text is None:
        p.warnings.insert(0, (
            "Auto-generated draft: keeps the intro untouched and removes sections already in memory. Review it and "
            "ensure critical fallback rules that must hold when memory is unavailable stay in this file."
        ))
    raw = insp.file.read_bytes()
    dest = _staged_path(memory, insp.display_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "file": insp.display_path,
        "original_digest": plug.digest(raw),
        "short": short,
        "mode": "auto" if text is None else "authored",
        "when": now.strftime("%Y-%m-%d %H:%M"),
    }
    guard.write_atomic(dest, json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
    p.saved = dest
    p.message = "Shortened draft staged. The instruction file was not modified."
    return p


# --- Apply and undo ---

@dataclass
class ShortenResult:
    ok: bool
    message: str
    backup: Optional[Path] = None
    warnings: List[str] = field(default_factory=list)


def shorten_log(memory: Path) -> List[dict]:
    path = layout.plugs_shortened_path(memory)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _save_shorten_log(memory: Path, entries: List[dict]) -> None:
    path = layout.plugs_shortened_path(memory)
    path.parent.mkdir(parents=True, exist_ok=True)
    guard.write_atomic(path, json.dumps(entries, ensure_ascii=False, indent=1) + "\n")


def _find_section(lines: List[str], prefixes: Tuple[str, ...]) -> Optional[Tuple[int, int]]:
    inside, start = False, None
    for idx, line in enumerate(lines):
        if _FENCE_RE.match(line):
            inside = not inside
            continue
        if inside or not line.startswith("## "):
            continue
        if start is not None:
            return start, idx
        heading = line[3:].strip().lower()
        if any(heading.startswith(pref) for pref in prefixes):
            start = idx
    return (start, len(lines)) if start is not None else None


def _append_to_section(lines: List[str], prefixes: Tuple[str, ...], new_lines: List[str],
                       heading_block: List[str]) -> List[str]:
    if not new_lines:
        return lines
    span = _find_section(lines, prefixes)
    if span is None:
        while lines and not lines[-1].strip():
            lines = lines[:-1]
        return lines + [""] + heading_block + new_lines
    start, end = span
    j = end
    while j > start + 1 and not lines[j - 1].strip():
        j -= 1
    before = [] if lines[j - 1].startswith("- ") else [""]
    after = [""] if j < len(lines) and lines[j].strip() else []
    return lines[:j] + before + new_lines + after + lines[j:]


def _updated_sources(memory: Path, insp: Inspection, short: str, date_str: str) -> Tuple[str, int, int]:
    src_file = layout.sources_path(memory)
    lines = src_file.read_text(encoding="utf-8").splitlines()
    original = {s.title: s for s in insp.sections}
    in_short = _digests(short)
    kept = {t for t, s in original.items() if (t, s.digest) in in_short}
    prefix = insp.prefix + "#"
    moved, to_remove = [], set()
    for entry in sources.read_registry(memory).entries:
        if entry.source.startswith(prefix) and entry.source[len(prefix):] not in kept:
            to_remove.add(entry.line - 1)
            moved.append(lines[entry.line - 1].rstrip() + " · removed on " + date_str)
    added_lines, seen = [], set()
    for title, part_lines in _parts(short):
        if title in kept or title in seen:
            continue
        seen.add(title)
        prev = original.get(title)
        target_pages = prev.pages if prev else []
        target = (
            "skip: shortened on %s; details in %s" % (date_str, ", ".join("[[%s]]" % p for p in target_pages))
            if target_pages else
            "skip: shortened on %s; summarizes what is already in memory" % date_str
        )
        added_lines.append("- `%s%s` · %s · %s" % (prefix, title, sources.digest("\n".join(part_lines)), target))
    lines = [ln for idx, ln in enumerate(lines) if idx not in to_remove]
    lines = _append_to_section(lines, ("read", "leíd", "leid"), added_lines, ["## Read", ""])
    lines = _append_to_section(
        lines, ("removed", "sacadas"), moved, ["## " + REMOVED_SECTION, "", REMOVED_NOTE, ""]
    )
    return "\n".join(lines) + "\n", len(moved), len(added_lines)


def apply_shortened(memory: Path, file_path: Path, home: Path, owner: str = "owner",
                    env: Optional[Dict[str, str]] = None, now: Optional[datetime] = None) -> ShortenResult:
    """Apply the staged shortened version, saving a backup and updating `sources.md`."""
    now = now or datetime.now()
    insp = inspect(memory, file_path, home, env)
    staged = _staged_path(memory, insp.display_path)
    try:
        data = json.loads(staged.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ShortenResult(
            False, "No shortened draft staged for `%s`. Run `memboard shorten %s --prepare` first." % (
                insp.display_path, insp.display_path),
        )
    if data.get("applied"):
        return ShortenResult(False, "Staged draft was already applied on %s. Prepare a fresh one first." % data["applied"])
    raw = insp.file.read_bytes()
    if plug.digest(raw) != data.get("original_digest"):
        return ShortenResult(
            False, "`%s` changed since the draft was prepared; nothing modified. Re-run with `--prepare`." % insp.display_path
        )
    if not insp.block:
        return ShortenResult(False, "`%s` no longer contains the memory plug block; nothing modified." % insp.display_path)
    short = str(data.get("short") or "")
    checked = _validate_short(insp, short)
    if not checked.ok:
        return ShortenResult(False, checked.message.replace("Nothing saved", "Nothing modified"))
    mem_err = guard.check_memory(memory)
    if mem_err:
        return ShortenResult(False, mem_err)

    date_str = now.strftime("%Y-%m-%d")
    src_file = layout.sources_path(memory)
    sources_old = src_file.read_text(encoding="utf-8")
    sources_new, moved_count, new_count = _updated_sources(memory, insp, short, date_str)
    new_bytes = (insp.block + short).encode("utf-8")
    pdir = layout.plugs_dir(memory)
    pdir.mkdir(exist_ok=True)
    backup = pdir / ("%s.%s.%s.before-shorten" % (insp.file.name, now.strftime("%Y%m%d-%H%M%S"), plug.digest(raw)))
    try:
        with guard.lock(memory):
            if not backup.exists():
                backup.write_bytes(raw)
            obj_id = guard.store_object(memory, sources_old)
            _save_bytes(insp.file, new_bytes)
            guard.write_atomic(src_file, sources_new)
            guard.append_log(
                memory, "shorten", "Sources",
                "By %s. Shortened `%s`: %d removed line(s) moved to '%s' and %d new section entry(ies) added. "
                "Previous `sources.md` in history/objects/%s."
                % (owner, insp.display_path, moved_count, REMOVED_SECTION, new_count, obj_id),
                now=now,
            )
            _save_shorten_log(memory, shorten_log(memory) + [{
                "file": insp.display_path,
                "when": now.strftime("%Y-%m-%d %H:%M"),
                "digest_before": plug.digest(raw),
                "digest_after": plug.digest(new_bytes),
                "backup": backup.name,
                "sources_before": obj_id,
                "sources_after": guard.digest(sources_new),
            }])
            data["applied"] = now.strftime("%Y-%m-%d %H:%M")
            guard.write_atomic(staged, json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    except guard.BusyError:
        return ShortenResult(False, guard.BUSY_MESSAGE)
    return ShortenResult(
        True,
        "Shortened `%s` to %s (was %s), keeping the memory block intact. Updated `sources.md` (%d moved, %d added)."
        % (insp.display_path, _kb(len(new_bytes)), _kb(len(raw)), moved_count, new_count),
        backup,
    )


def undo_shortened(memory: Path, file_path: Path, home: Path, owner: str = "owner",
                   now: Optional[datetime] = None) -> ShortenResult:
    """Restore `file_path` to its pre-shorten backup and revert `sources.md` if untouched since."""
    now = now or datetime.now()
    real = file_path.resolve()
    display_path = _display_path(real, home)
    entries = shorten_log(memory)
    active = [i for i, e in enumerate(entries) if e.get("file", e.get("archivo")) == display_path and not (e.get("undone") or e.get("deshecho"))]
    if not active:
        return ShortenResult(False, "No shortened operation to undo for `%s`." % display_path)
    entry = entries[active[-1]]
    pdir = layout.plugs_dir(memory)
    backup = pdir / str(entry.get("backup") or entry.get("copia"))
    if not backup.is_file():
        return ShortenResult(False, "Backup before shortening is missing (%s); nothing changed." % backup)
    obj_id = str(entry.get("sources_before") or entry.get("fuentes_antes") or "")
    obj_path = layout.history_objects_dir(memory) / obj_id
    warnings: List[str] = []
    prev_copy = None
    try:
        with guard.lock(memory):
            current = real.read_bytes()
            expected_after = entry.get("digest_after") or entry.get("huella_despues")
            if plug.digest(current) != expected_after:
                prev_copy = pdir / ("%s.%s.%s.before-undo" % (real.name, now.strftime("%Y%m%d-%H%M%S"), plug.digest(current)))
                prev_copy.write_bytes(current)
                warnings.append("File had changed after shortening; previous state backed up at `%s`." % _display_path(prev_copy, home))
            _save_bytes(real, backup.read_bytes())
            src_file = layout.sources_path(memory)
            today_src = src_file.read_text(encoding="utf-8") if src_file.is_file() else ""
            expected_src = entry.get("sources_after") or entry.get("fuentes_despues")
            if guard.digest(today_src) == expected_src and obj_path.is_file():
                saved_id = guard.store_object(memory, today_src)
                guard.write_atomic(src_file, obj_path.read_text(encoding="utf-8"))
                guard.append_log(
                    memory, "shorten", "Sources",
                    "By %s. Undid shortening of `%s`; `sources.md` restored (previous in history/objects/%s)."
                    % (owner, display_path, saved_id),
                    now=now,
                )
            else:
                warnings.append("`sources.md` changed after shortening so it was left untouched; inspect with `memboard sources`.")
            entry["undone"] = now.strftime("%Y-%m-%d %H:%M")
            _save_shorten_log(memory, entries)
    except guard.BusyError:
        return ShortenResult(False, guard.BUSY_MESSAGE)
    return ShortenResult(True, "Restored `%s` to its state before shortening." % display_path, prev_copy, warnings)


# --- Formatting ---

def _pages_list(names: List[str]) -> str:
    quoted = ["`%s`" % n for n in names]
    return quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + " and " + quoted[-1]


def format_inspection(insp: Inspection, command: str = "memboard") -> str:
    lines = ["`%s` (%s, %d lines), plugged into this memory." % (insp.display_path, _kb(insp.bytes), insp.lines), ""]
    if insp.prefix is None:
        lines += [
            "Not tracked in `sources.md` yet, so all sections show as unread. Add `%s#` under 'Tracked locations' "
            "and record read sections under 'Read'." % insp.display_path, "",
        ]
    lines.append("Sections according to `sources.md`:")
    for sec in insp.sections:
        row = "  - %s (%s): %s" % (sec.title, _kb(sec.bytes), STATUS_TEXT[sec.status])
        if sec.status == IN_MEMORY:
            row += ", in %s (safe to remove)." % _pages_list(sec.pages)
        elif sec.status == SKIPPED:
            row += (": summarizes %s." % _pages_list(sec.pages)) if sec.pages else ": skipped intentionally."
        else:
            row += "%s." % ("; " + sec.note if sec.note else "")
        lines.append(row)
    lines.append("")
    if insp.readers:
        lines.append("Who reads it:")
        for r in insp.readers:
            warns = limits_exceeded(r, insp.bytes, insp.lines)
            scope = "as a personal file" if r.personal else "in its project"
            lines.append("  - %s (%s): %s." % (r.name, scope, "; ".join(warns) if warns else "fits within limits"))
    else:
        lines.append("No installed agent currently loads this file.")
    lines += ["", "Out of %s, %s are already in memory." % (_kb(insp.bytes), _kb(insp.in_memory)), ""]
    lines += [
        "How to shorten:",
        "  1. Move any 'unread' or 'changed' sections you want to keep to memory pages (`%s note`) and update `sources.md`." % command,
        "  2. Stage a draft: %s shorten %s --prepare [--file SHORT.md]" % (command, insp.display_path),
        "  3. Review and apply: %s shorten %s --apply (backup saved; revert with `--undo`)." % (command, insp.display_path),
    ]
    return "\n".join(lines)


def format_prepared(insp: Inspection, p: Prepared, command: str = "memboard") -> str:
    if not p.ok:
        return p.message
    out = [
        p.message, "",
        "Before: %s, %d lines. After: %s, %d lines." % (_kb(insp.bytes), insp.lines, _kb(p.bytes), p.lines),
    ]
    if p.removed:
        out += ["", "Removed sections:"]
        for sec in p.removed:
            where = "in %s" % _pages_list(sec.pages) if sec.status == IN_MEMORY and sec.pages else "skipped"
            out.append("  - %s (%s): %s." % (sec.title, _kb(sec.bytes), where))
    if p.kept:
        out += ["", "Kept as-is: " + ", ".join(p.kept) + "."]
    if p.added:
        out += ["", "Added or edited: " + ", ".join(p.added) + "."]
    if insp.readers:
        fits = [r.name for r in insp.readers if not limits_exceeded(r, p.bytes, p.lines, insp.bytes)]
        out += ["", "Fits within limits for: %s." % (", ".join(fits) if fits else "none")]
    for warn in p.warnings:
        out.append("Warning: " + warn)
    if p.saved:
        out += ["", "Staged at `%s`." % p.saved]
    out.append("To apply: %s shorten %s --apply" % (command, insp.display_path))
    return "\n".join(out)
