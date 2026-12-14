"""Where the user's memory folder lives on this machine.

Resolved in order: explicit CLI argument, `MEMBOARD_MEMORY` (or legacy `MEMBOARD_MEMORIA`),
saved pointer in `~/.config/memboard/memory` (or legacy `memoria`), or nearest ancestor directory
containing `MEMORY.md` (or legacy `MEMORIA.md`). No paths are hardcoded.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

from . import layout

ENV_VAR = "MEMBOARD_MEMORY"
LEGACY_ENV_VAR = "MEMBOARD_MEMORIA"


def config_dir(home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> Path:
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    base = env.get("XDG_CONFIG_HOME") or env.get("APPDATA")
    return (Path(base) if base else home / ".config") / "memboard"


def _pointer(home: Path, env: Dict[str, str]) -> Path:
    folder = config_dir(home, env)
    en = folder / "memory"
    if en.is_file():
        return en
    es = folder / "memoria"
    if es.is_file():
        return es
    return en


def is_memory(folder: Path) -> bool:
    folder = Path(folder)
    return (folder / layout.RULES_FILE).is_file() or (folder / layout.LEGACY_RULES_FILE).is_file()


def locate(given: Optional[str] = None, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
           cwd: Optional[Path] = None) -> Optional[Path]:
    """Return the active memory directory, or `None` if none is configured or found."""
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    if given:
        return Path(given).expanduser()
    for var in (ENV_VAR, LEGACY_ENV_VAR):
        if env.get(var):
            return Path(env[var]).expanduser()
    ptr = _pointer(home, env)
    if ptr.is_file():
        saved = ptr.read_text(encoding="utf-8").strip()
        if saved:
            return Path(saved).expanduser()
    start = (cwd or Path.cwd()).resolve()
    for candidate in [start] + list(start.parents):
        if is_memory(candidate):
            return candidate
    return None


def remember(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> Path:
    """Save the user's default memory folder path in their config directory."""
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    ptr = config_dir(home, env) / "memory"
    ptr.parent.mkdir(parents=True, exist_ok=True)
    ptr.write_text(str(memory) + "\n", encoding="utf-8")
    return ptr
