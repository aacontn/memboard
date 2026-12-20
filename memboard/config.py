"""User and memory settings.

Two scopes exist:
- `memory`: stored in `<memory>/settings.json` (or legacy `ajustes.json`) and synced across machines.
- `host`: stored in `~/.config/memboard/settings.json` (or legacy `ajustes.json`) for this machine only.

Legacy Spanish setting keys and values are accepted transparently on read.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from . import layout
from . import paths as _paths

FILE_NAME = "settings.json"
LEGACY_FILE_NAME = "ajustes.json"
MEMORY, HOST = "memory", "host"
TEXT, NUMBER, BOOLEAN = "text", "number", "boolean"

SettingValue = Union[str, int, bool]


@dataclass(frozen=True)
class Setting:
    key: str
    kind: str
    default: SettingValue
    scope: str                       # MEMORY: travels with the memory · HOST: local machine only
    description: str
    cli_only: bool = False           # names an executable command: only editable from the CLI
    choices: Tuple[str, ...] = ()


DEFINED: List[Setting] = [
    Setting("owner", TEXT, "owner", MEMORY,
            "Author name used for changes you make manually or from the web UI. Lowercase ASCII with hyphens."),
    Setting("summary.max_chars", NUMBER, 240, MEMORY,
            "Maximum character length of a page summary."),
    Setting("page.long_kb", NUMBER, 12, MEMORY,
            "Size threshold in KB above which health checks suggest splitting a long page."),
    Setting("page.stale_days", NUMBER, 365, MEMORY,
            "Days without updates after which health checks flag a page as potentially stale."),
    Setting("always_read.max_kb", NUMBER, 8, MEMORY,
            "Combined size budget in KB for pages in 'Always read' before warning. Every agent reads them first."),
    Setting("review.every_days", NUMBER, 7, MEMORY,
            "How often (in days) to remind you to run a memory review. Reminder only; nothing runs on its own."),
    Setting("review.max_proposals", NUMBER, 12, MEMORY,
            "Maximum number of proposals kept from a single review run."),
    Setting("review.command", TEXT, "", HOST,
            "Agent command used to run memory reviews on this machine. Empty: ask an agent manually in a session.",
            cli_only=True),
    Setting("search.command", TEXT, "", HOST,
            "Program that turns text into vectors for semantic search alongside keyword search. "
            "Empty: keyword search only. Memboard never calls a model on its own.",
            cli_only=True),
    Setting("sessions.read", BOOLEAN, False, HOST,
            "Allow Memboard to read local agent transcripts on this machine to build a proposal prompt. "
            "Off by default; nothing is read while disabled."),
    Setting("capture.command", TEXT, "", HOST,
            "Agent command that extracts what is worth remembering when a session ends. Empty: capture disabled.",
            cli_only=True),
    Setting("capture.mode", TEXT, "propose", MEMORY,
            "What happens to captured session items: `propose` saves everything as proposals for your approval; "
            "`note` writes explicit user facts directly (with undo history) and leaves uncertain items as proposals.",
            choices=("propose", "note")),
    Setting("capture.programs", BOOLEAN, False, MEMORY,
            "Also read sessions that a program ran rather than you (for example `claude -p` from a scheduled job). "
            "Off by default: nobody is talking in them, and they are often summaries of other sessions."),
    Setting("capture.min_messages", NUMBER, 1, MEMORY,
            "Minimum number of user messages required in a session before end-of-session capture runs."),
    Setting("expires.warn_days", NUMBER, 14, MEMORY,
            "Days in advance to warn about facts tagged with `(expires YYYY-MM-DD)`."),
    Setting("handoff.days", NUMBER, 30, MEMORY,
            "Days during which a handoff is injected in full at session start. Older handoffs only show a notice. "
            "Zero: always inject in full."),
    Setting("context.max_chars", NUMBER, 3500, MEMORY,
            "Maximum characters injected about the current working folder at session start. Zero: disabled."),
    Setting("export.output", TEXT, "", HOST,
            "Default output folder when exporting the memory to agent formats. Empty: system temp folder."),
    Setting("view.port", NUMBER, 0, HOST,
            "TCP port on 127.0.0.1 for the local web UI (`memboard open`). Zero: pick any free port."),
    Setting("view.minutes", NUMBER, 30, HOST,
            "Idle timeout in minutes before the local web UI server shuts down automatically."),
    Setting("rules.codex_session", BOOLEAN, False, HOST,
            "Allow the Rules view to inspect the first record of your latest Codex session to show its base system "
            "prompt. Never reads conversation messages."),
]

_BY_KEY: Dict[str, Setting] = {s.key: s for s in DEFINED}

LEGACY_KEY_MAP: Dict[str, str] = {
    "persona": "owner",
    "resumen.tope": "summary.max_chars",
    "pagina.larga_kb": "page.long_kb",
    "pagina.vieja_dias": "page.stale_days",
    "siempre.tope_kb": "always_read.max_kb",
    "sueno.cada_dias": "review.every_days",
    "sueno.tope": "review.max_proposals",
    "sueno.con": "review.command",
    "buscar.con": "search.command",
    "sesiones.leer": "sessions.read",
    "captura.con": "capture.command",
    "captura.modo": "capture.mode",
    "captura.programas": "capture.programs",
    "captura.minimo": "capture.min_messages",
    "vence.aviso_dias": "expires.warn_days",
    "traspaso.dias": "handoff.days",
    "contexto.tope": "context.max_chars",
    "exportar.salida": "export.output",
    "ver.puerto": "view.port",
    "ver.minutos": "view.minutes",
    "reglas.sesion_codex": "rules.codex_session",
}

_LEGACY_CAPTURE_MODE = {"sugerir": "propose", "anotar": "note"}


def resolve_key(key: str) -> str:
    return LEGACY_KEY_MAP.get(key, key)


def _file_for(scope: str, memory: Path, home: Path, env: Dict[str, str]) -> Path:
    if scope == MEMORY:
        return layout.settings_path(memory)
    folder = _paths.config_dir(home, env)
    en = folder / FILE_NAME
    if en.is_file():
        return en
    es = folder / LEGACY_FILE_NAME
    if es.is_file():
        return es
    return en


def _load_json(path: Path) -> Dict[str, SettingValue]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, SettingValue] = {}
    for k, v in raw.items():
        ck = resolve_key(k)
        if ck == "capture.mode" and isinstance(v, str):
            v = _LEGACY_CAPTURE_MODE.get(v.strip().lower(), v)
        if ck not in out or k == ck:
            out[ck] = v
    return out


def _valid_value(setting: Setting, val: object) -> bool:
    if setting.kind == NUMBER:
        return isinstance(val, int) and not isinstance(val, bool) and val >= 0
    if setting.kind == BOOLEAN:
        return isinstance(val, bool)
    return isinstance(val, str) and (not setting.choices or val in setting.choices)


def _env(home: Optional[Path], env: Optional[Dict[str, str]]) -> Tuple[Path, Dict[str, str]]:
    return home or Path.home(), dict(os.environ) if env is None else env


def read_all(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> Dict[str, SettingValue]:
    """Return all settings with their active values, ignoring malformed entries."""
    home, env = _env(home, env)
    out: Dict[str, SettingValue] = {s.key: s.default for s in DEFINED}
    for scope in (MEMORY, HOST):
        saved = _load_json(_file_for(scope, Path(memory), home, env))
        for setting in DEFINED:
            if setting.scope == scope and setting.key in saved and _valid_value(setting, saved[setting.key]):
                out[setting.key] = saved[setting.key]
    return out


def get(memory: Path, key: str, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> SettingValue:
    return read_all(memory, home, env)[resolve_key(key)]


def describe_all(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> List[dict]:
    """Return every setting with its current value, default, scope, and description."""
    values = read_all(memory, home, env)
    return [
        {
            "key": s.key,
            "type": s.kind,
            "value": values[s.key],
            "default": s.default,
            "scope": s.scope,
            "description": s.description,
            "modified": values[s.key] != s.default,
            "cli_only": s.cli_only,
        }
        for s in DEFINED
    ]


def _parse(setting: Setting, text: SettingValue) -> Tuple[Optional[SettingValue], str]:
    if setting.kind == NUMBER:
        try:
            num = int(str(text).strip())
        except ValueError:
            return None, "`%s` expects a whole number; '%s' is not one." % (setting.key, text)
        if num < 0:
            return None, "`%s` cannot be negative." % setting.key
        return num, ""
    if setting.kind == BOOLEAN:
        if isinstance(text, bool):
            return text, ""
        flat = str(text).strip().lower()
        if flat in ("yes", "y", "true", "1", "on", "si", "sí"):
            return True, ""
        if flat in ("no", "n", "false", "0", "off"):
            return False, ""
        return None, "`%s` expects yes or no." % setting.key
    cleaned = " ".join(str(text).split())
    if setting.key == "capture.mode":
        cleaned = _LEGACY_CAPTURE_MODE.get(cleaned.lower(), cleaned)
    if setting.choices and cleaned.lower() not in setting.choices:
        return None, "`%s` only accepts %s; got '%s'." % (
            setting.key, " or ".join("`%s`" % c for c in setting.choices), cleaned)
    if setting.choices:
        cleaned = cleaned.lower()
    if setting.key == "owner":
        from .page import valid_name
        if not valid_name(cleaned):
            return None, (
                "'%s' is not a valid author slug: use lowercase ASCII letters, digits, and hyphens "
                "(for example `ana` or `ana-smith`)." % cleaned
            )
    return cleaned, ""


def _write_atomic(path: Path, data: Dict[str, SettingValue]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".memboard-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(str(tmp), str(path))


def set_value(memory: Path, key: str, value: SettingValue, home: Optional[Path] = None,
              env: Optional[Dict[str, str]] = None, from_web: bool = False) -> Tuple[bool, str]:
    """Update a setting in its designated scope. Executable command settings cannot be changed from the web UI."""
    home, env = _env(home, env)
    canonical = resolve_key(key)
    setting = _BY_KEY.get(canonical)
    if setting is None:
        return False, "Unknown setting `%s`. Available settings: %s." % (key, ", ".join(sorted(_BY_KEY)))
    if from_web and setting.cli_only:
        return False, (
            "`%s` specifies a program to run on this machine and can only be changed from the CLI: "
            "`memboard settings %s <value>`." % (setting.key, setting.key)
        )
    parsed, err = _parse(setting, value)
    if err:
        return False, err
    path = _file_for(setting.scope, Path(memory), home, env)
    try:
        raw_disk = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw_disk, dict):
            raw_disk = {}
    except (OSError, ValueError):
        raw_disk = {}
    # Remove any legacy Spanish alias for the same key so we don't leave two conflicting entries.
    for es_key, en_key in LEGACY_KEY_MAP.items():
        if en_key == setting.key:
            raw_disk.pop(es_key, None)
    if parsed == setting.default:
        raw_disk.pop(setting.key, None)
    else:
        raw_disk[setting.key] = parsed
    _write_atomic(path, raw_disk)
    where = "in memory" if setting.scope == MEMORY else "on this machine"
    shown = ("yes" if parsed else "no") if setting.kind == BOOLEAN else json.dumps(parsed, ensure_ascii=False)
    return True, "Set `%s` to %s (%s)." % (setting.key, shown, where)


def reset_value(memory: Path, key: str, home: Optional[Path] = None,
                env: Optional[Dict[str, str]] = None, from_web: bool = False) -> Tuple[bool, str]:
    """Reset a setting back to its default value."""
    canonical = resolve_key(key)
    setting = _BY_KEY.get(canonical)
    if setting is None:
        return False, "Unknown setting `%s`." % key
    return set_value(memory, setting.key, setting.default, home, env, from_web)
