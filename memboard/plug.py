"""Plug a Memboard memory into an agent instruction file, and cleanly unplug or restore it.

The plug is a delimited block placed at the very top of the instruction file without removing or altering
any existing content. Before touching a file, a full byte-for-byte backup and SHA-256 digest are saved in
`plugs/` inside the memory, and `unplug` verifies against that digest whether the file returned to its exact
pre-plug state. Both current English (`<!-- memboard: start ... -->`) and legacy Spanish
(`<!-- memboard: inicio ... -->`) blocks are recognized transparently.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import layout, paths

START_MARKER = "<!-- memboard: start · managed by `memboard`; do not edit by hand -->"
END_MARKER = "<!-- memboard: end -->"

LEGACY_START_MARKER = "<!-- memboard: inicio · este bloque lo pone y lo quita `memboard`; no lo edites a mano -->"
LEGACY_END_MARKER = "<!-- memboard: fin -->"

PLUGS_DIR = layout.PLUGS_DIR
LOG_FILE = "log.json"

_BLOCK_DELIMITERS: Tuple[Tuple[str, str], ...] = (
    ("<!-- memboard: start", END_MARKER),
    ("<!-- memboard: inicio", LEGACY_END_MARKER),
)
_MEMORY_PATH_PATTERNS = (
    re.compile(r"You have a shared memory at `([^`]+)`"),
    re.compile(r"shared memory at `([^`]+)`"),
    re.compile(r"Tienes una memoria en `([^`]+)`"),
    re.compile(r"memoria en `([^`]+)`"),
)


@dataclass
class PlugResult:
    """Outcome of plugging, unplugging, or restoring an instruction file."""
    changed: bool
    message: str
    identical: Optional[bool] = None   # on unplug/restore: True if bytes match original pre-plug file
    backup: str = ""


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def _display_path(path: Path, home: Path) -> str:
    for base in (home, home.resolve()):
        try:
            return "~/" + path.relative_to(base).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def block(memory: str, command: Optional[str] = None) -> str:
    lines = [
        START_MARKER,
        "You have a shared memory at `%s`: what is known about the owner and their work. Before answering or "
        "starting a task, check what it says about your task: if a \"Memboard\" block with the index already "
        "arrived at session start, you already have it; otherwise read `%s/index.md`. Always open every page in "
        "\"Always read\" plus any pages relevant to your task. Whenever something worth remembering comes up "
        "(a fact, decision, preference, or where work left off), note it; before your first note of the session, "
        "read the rules in `%s/MEMORY.md`." % (memory, memory, memory),
    ]
    if command:
        lines.append(
            "To note, search, or undo in it, use the command `%s` (for example `%s search <words>`, `%s note`, "
            "`%s undo`); never edit its files by hand." % (command, command, command, command)
        )
    lines += [
        "If that folder is unavailable (for example, an external drive is unplugged), continue with this file "
        "as usual and mention that you are working without the shared memory.",
        END_MARKER,
        "",
        "",
    ]
    return "\n".join(lines)


def split_block(text: str) -> Optional[Tuple[str, str, str]]:
    """Return `(before, plug_block, after)` if `text` contains an English or legacy Spanish plug block,
    or `None` if not plugged."""
    best: Optional[Tuple[int, str]] = None
    for start_prefix, end_marker in _BLOCK_DELIMITERS:
        idx = text.find(start_prefix)
        if idx < 0:
            continue
        close_idx = text.find("-->", idx)
        if close_idx < 0 or "\n" in text[idx:close_idx]:
            continue
        if best is None or idx < best[0]:
            best = (idx, end_marker)
    if best is None:
        return None
    i, end_marker = best
    j = text.find(end_marker, i)
    if j < 0:
        return None
    end = j + len(end_marker)
    # The plug block is written with a blank line after it; remove that separator alongside the block.
    for tail in ("\n\n", "\r\n\r\n", "\n", "\r\n"):
        if text.startswith(tail, end):
            end += len(tail)
            break
    return text[:i], text[i:end], text[end:]


def plugged_memory(file_path: Path) -> Optional[str]:
    """Return the memory path referenced by `file_path`'s plug block, `""` if malformed, or `None` if unplugged."""
    try:
        parts = split_block(Path(file_path).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    if not parts:
        return None
    for pattern in _MEMORY_PATH_PATTERNS:
        matched = pattern.search(parts[1])
        if matched:
            return matched.group(1)
    return ""


def _normalize_entry(raw: Dict[str, Any]) -> Dict[str, Any]:
    out = layout.normalize_plug_entry(raw)
    if "huella_antes" in out and "before_digest" not in out:
        out["before_digest"] = out.pop("huella_antes")
    elif "huella_antes" in out:
        out.pop("huella_antes", None)
    if "creado" in out and "created" not in out:
        out["created"] = out.pop("creado")
    elif "creado" in out:
        out.pop("creado", None)
    return out


def _read_log(memory: Path) -> List[dict]:
    path = layout.plugs_log_path(Path(memory))
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    return [_normalize_entry(item) for item in raw if isinstance(item, dict)]


def _write_bytes_atomic(path: Path, raw: bytes) -> None:
    """Write `raw` bytes atomically without changing existing file permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".memboard-tmp")
    tmp.write_bytes(raw)
    if path.exists():
        try:
            shutil.copymode(str(path), str(tmp))
        except OSError:
            pass
    os.replace(str(tmp), str(path))


def plug_log(memory: Path) -> List[dict]:
    """Return all recorded plug operations for `memory` (which files were plugged, when, and their backups)."""
    return _read_log(memory)


def _append_log(memory: Path, entry: dict) -> None:
    entries = _read_log(memory) + [entry]
    log_path = layout.plugs_log_path(Path(memory))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _write_bytes_atomic(log_path, (json.dumps(entries, ensure_ascii=False, indent=1) + "\n").encode("utf-8"))


def plug(
    file_path: Path,
    memory: Path,
    home: Optional[Path] = None,
    display_path: Optional[str] = None,
    now: Optional[datetime] = None,
    command: Optional[str] = None,
    create: bool = False,
) -> PlugResult:
    """Insert or update the memory plug block at the top of `file_path`.

    `display_path` controls how the memory path is written inside the block (defaults to `~/...` relative to
    `home`); `command` specifies how `memboard` is invoked on this machine. When `create=True` and `file_path`
    does not exist yet, create it containing only the plug block and record that Memboard created it.
    """
    file_path = Path(file_path)
    memory = Path(memory)
    home = Path(home) if home is not None else Path.home()
    if not paths.is_memory(memory):
        return PlugResult(False, "Not a memory folder: missing `MEMORY.md` in %s." % memory)
    created = False
    if not file_path.is_file():
        if not create or file_path.exists():
            return PlugResult(False, "File %s does not exist." % file_path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        created = True
    real = file_path.resolve()  # if `file_path` is a symlink, write through to its target
    raw = b"" if created else real.read_bytes()
    text = raw.decode("utf-8")
    new_block = block(display_path or _display_path(memory.resolve(), home), command)
    parts = split_block(text)
    if parts and parts[1] == new_block:
        return PlugResult(False, "Already plugged.")
    if parts:
        # Update existing plug block in place; the original pre-plug backup remains valid.
        _write_bytes_atomic(real, (parts[0] + new_block + parts[2]).encode("utf-8"))
        return PlugResult(True, "Updated existing plug block.")

    now = now or datetime.now()
    folder = layout.plugs_dir(memory)
    folder.mkdir(parents=True, exist_ok=True)
    backup_path = folder / ("%s.%s.%s.before" % (real.name, now.strftime("%Y%m%d-%H%M%S"), digest(raw)))
    if not backup_path.exists():
        backup_path.write_bytes(raw)
    _write_bytes_atomic(real, (new_block + text).encode("utf-8"))
    entry: Dict[str, Any] = {
        "file": _display_path(real, home),
        "when": now.strftime("%Y-%m-%d %H:%M"),
        "before_digest": digest(raw),
        "backup": backup_path.name,
    }
    if created:
        entry["created"] = True
        _append_log(memory, entry)
        return PlugResult(True, "Plugged. File did not exist yet, so it was created with the memory block.")
    _append_log(memory, entry)
    return PlugResult(True, "Plugged. Nothing was removed from the file.", backup=str(backup_path))


def _latest_entry(memory: Path, real: Path, home: Path) -> Optional[dict]:
    target = _display_path(real, home)
    matching = [e for e in _read_log(memory) if e.get("file") == target]
    return matching[-1] if matching else None


def unplug(
    file_path: Path,
    memory: Optional[Path] = None,
    home: Optional[Path] = None,
) -> PlugResult:
    """Remove only the plug block from `file_path`. If a plug log entry exists, verify whether the remaining
    bytes match the original pre-plug digest while preserving any edits made afterwards."""
    file_path = Path(file_path)
    home = Path(home) if home is not None else Path.home()
    if not file_path.is_file():
        return PlugResult(False, "File %s does not exist." % file_path)
    real = file_path.resolve()
    text = real.read_bytes().decode("utf-8")
    parts = split_block(text)
    if not parts:
        return PlugResult(False, "Not plugged: file does not contain a Memboard block.")
    cleaned = (parts[0] + parts[2]).encode("utf-8")
    mem_path = Path(memory) if memory is not None else None
    entry = _latest_entry(mem_path, real, home) if mem_path and mem_path.is_dir() else None
    if entry and entry.get("created") and not cleaned.strip():
        real.unlink()
        return PlugResult(
            True,
            "Unplugged. The file had been created by Memboard and had no other content, so it was removed.",
            True,
        )
    _write_bytes_atomic(real, cleaned)
    if not entry or mem_path is None:
        return PlugResult(True, "Unplugged. No plug log available to compare against the pre-plug file.")
    backup = str(layout.plugs_dir(mem_path) / str(entry.get("backup", "")))
    if digest(cleaned) == entry.get("before_digest"):
        return PlugResult(True, "Unplugged. File is byte-for-byte identical to before it was plugged.", True, backup)
    return PlugResult(
        True,
        "Unplugged. File differs from before it was plugged because it was edited afterwards; those edits were "
        "preserved. The pre-plug backup is still saved.",
        False,
        backup,
    )


def restore(
    file_path: Path,
    memory: Path,
    home: Optional[Path] = None,
) -> PlugResult:
    """Restore `file_path` to its exact pre-plug backup, first saving a snapshot of its current contents."""
    file_path = Path(file_path)
    memory = Path(memory)
    home = Path(home) if home is not None else Path.home()
    real = file_path.resolve()
    entry = _latest_entry(memory, real, home)
    if not entry:
        return PlugResult(False, "No plug record found for this file.")
    folder = layout.plugs_dir(memory)
    backup_path = folder / str(entry.get("backup", ""))
    if not backup_path.is_file():
        return PlugResult(False, "Backup file %s is missing." % backup_path)
    current = real.read_bytes()
    now = datetime.now()
    pre_restore = folder / ("%s.%s.%s.before-restore" % (real.name, now.strftime("%Y%m%d-%H%M%S"), digest(current)))
    pre_restore.write_bytes(current)
    _write_bytes_atomic(real, backup_path.read_bytes())
    return PlugResult(
        True,
        "Restored the original pre-plug file. Its previous state was saved before restoring.",
        True,
        str(pre_restore),
    )
