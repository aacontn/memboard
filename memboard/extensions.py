"""Inspect and toggle installed agent MCP servers, plugins, and skills across scopes.

Reads only agent config files, extracts MCP server names, hostnames/commands, and env var names
(never values or secret arguments), and toggles enabled flags safely with `.memboard-before` backups.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from . import redact
from .instructions import _expand, _installed, catalog

MCP, PLUGIN, SKILL = "mcp", "plugin", "skill"
GLOBAL, PROJECT = "global", "project"
BACKUP_SUFFIX = ".memboard-before"
MAX_DESC_CHARS = 280
MAX_CONFIG_BYTES = 2 * 1024 * 1024

CLAUDE, CLAUDE_APP, CODEX, GEMINI = "claude-code", "claude-app", "codex", "gemini-cli"
NAMES = {CLAUDE: "Claude Code", CLAUDE_APP: "Claude (desktop app)", CODEX: "Codex", GEMINI: "Gemini CLI"}
EFFECT_NOTE = {
    CLAUDE: "Takes effect in your next Claude Code session.",
    CLAUDE_APP: "Takes effect after restarting the Claude desktop app.",
    CODEX: "Takes effect in your next Codex session.",
    GEMINI: "Takes effect when reopening Gemini CLI.",
}
PROJECT_SCOPE_NOTE = "Project-scoped extensions can only be toggled inside that project."


@dataclass
class Extension:
    id: str
    agent: str
    kind: str
    name: str
    title: str
    description: str = ""
    scope: str = GLOBAL
    project: str = ""
    enabled: bool = True
    disabled_in: List[str] = field(default_factory=list)
    source_label: str = ""
    provides: Optional[Dict[str, int]] = None
    transport: str = ""
    detail: str = ""
    env_vars: List[str] = field(default_factory=list)
    config_file: str = ""
    toggleable: bool = False
    why_not: str = ""
    commands: List[Dict[str, str]] = field(default_factory=list)
    effect: str = ""
    bytes: int = 0
    recipe: Optional[tuple] = None


@dataclass
class ExtensionState:
    agents: List[Dict[str, str]] = field(default_factory=list)
    projects: List[Dict[str, str]] = field(default_factory=list)
    items: List[Extension] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


# --- Safe readers & helpers ---

def _display_path(path: Path, home: Path) -> str:
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return path.as_posix()


def _read_raw(path: Path) -> Optional[bytes]:
    try:
        if not path.is_file() or path.stat().st_size > MAX_CONFIG_BYTES * 8:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _read_json(path: Path, warnings: Optional[List[str]] = None, home: Optional[Path] = None) -> dict:
    raw = _read_raw(path)
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        if warnings is not None:
            warnings.append("Could not parse %s: invalid JSON." % _display_path(path, home or path))
        return {}
    return data if isinstance(data, dict) else {}


def _dict(val: Any) -> dict:
    return val if isinstance(val, dict) else {}


def _list(val: Any) -> list:
    return val if isinstance(val, list) else []


def _clean_desc(text: Any) -> str:
    flat = " ".join(str(text or "").split())
    flat = redact.redact(flat)[0]
    return flat if len(flat) <= MAX_DESC_CHARS else flat[:MAX_DESC_CHARS - 1].rstrip() + "…"


def _quote_arg(name: str) -> str:
    return shlex.quote(str(name))


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def _scope_tag(project: str) -> str:
    return "p" + hashlib.sha256(project.encode("utf-8")).hexdigest()[:8] if project else "g"


def _ext_id(agent: str, kind: str, project: str, name: str) -> str:
    return ":".join((agent, kind, _scope_tag(project), name))


# --- Skills ---

_FIELD_RE = re.compile(r"^([A-Za-z][\w-]*):\s*(.*)$")


def _skill_frontmatter(folder: Path) -> Dict[str, str]:
    try:
        with open(str(folder / "SKILL.md"), encoding="utf-8", errors="replace") as fh:
            text = fh.read(16384)
    except OSError:
        return {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    fields: Dict[str, str] = {}
    current: Optional[str] = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = _FIELD_RE.match(line)
        if m and not line.startswith((" ", "\t")):
            current = m.group(1)
            val = m.group(2).strip()
            fields[current] = "" if val in (">", "|", ">-", "|-", ">+", "|+") else val.strip("\"'")
        elif current and line.startswith((" ", "\t")):
            fields[current] = (fields[current] + " " + line.strip()).strip()
    return fields


def _skills_in(folder: Path) -> List[Tuple[str, Path, Dict[str, str]]]:
    out = []
    try:
        children = sorted(folder.iterdir(), key=lambda p: p.name.lower()) if folder.is_dir() else []
    except OSError:
        children = []
    for child in children:
        if child.name.startswith(".") or not (child / "SKILL.md").is_file():
            continue
        meta = _skill_frontmatter(child)
        out.append((meta.get("name") or child.name, child, meta))
    return out


def _skill_bytes(name: str, meta: Dict[str, str]) -> int:
    parts = [name, meta.get("description", ""), meta.get("when_to_use", "")]
    return len(" ".join(p for p in parts if p).encode("utf-8"))


def _make_skill(agent: str, name: str, folder: Path, meta: Dict[str, str], home: Path,
                project: str = "") -> Extension:
    source_label = ""
    if folder.is_symlink():
        try:
            source_label = "Symlink to %s" % _display_path(folder.resolve(), home)
        except OSError:
            source_label = ""
    return Extension(
        id=_ext_id(agent, SKILL, project, name), agent=agent, kind=SKILL, name=name, title=name,
        description=_clean_desc(meta.get("description")), scope=PROJECT if project else GLOBAL,
        project=project, source_label=source_label, config_file=_display_path(folder, home),
        effect=EFFECT_NOTE[agent], bytes=_skill_bytes(name, meta),
    )


# --- MCP servers ---

def _make_mcp(agent: str, name: str, raw_def: Any, config_path: Path, home: Path,
              project: str = "", env_vars: Optional[List[str]] = None) -> Extension:
    defn = _dict(raw_def)
    transport, detail = "", ""
    url = defn.get("url") or defn.get("httpUrl") or defn.get("serverUrl")
    if isinstance(defn.get("command"), str) and defn["command"].strip():
        transport, detail = "stdio", (Path(defn["command"].strip()).name.split() or [""])[0]
    elif isinstance(url, str) and url.strip():
        transport = "http"
        try:
            detail = urlparse(url.strip()).hostname or ""
        except ValueError:
            detail = ""
    names = list(env_vars) if env_vars is not None else sorted(str(k) for k in _dict(defn.get("env")))
    return Extension(
        id=_ext_id(agent, MCP, project, name), agent=agent, kind=MCP, name=name, title=name,
        scope=PROJECT if project else GLOBAL, project=project, transport=transport,
        detail=_clean_desc(detail), env_vars=names, config_file=_display_path(config_path, home),
        effect=EFFECT_NOTE[agent],
    )


# --- Minimal TOML parser ---

@dataclass
class TomlTable:
    keys: Tuple[str, ...]
    is_array: bool
    heading_line: int
    values: Dict[str, Any] = field(default_factory=dict)
    lines: Dict[str, int] = field(default_factory=dict)


_TOML_HEAD_RE = re.compile(r"^\s*(\[\[?)\s*([^\[\]]+?)\s*(\]\]?)\s*(?:#.*)?$")
_TOML_ASSIGN_RE = re.compile(
    r"^\s*((?:[A-Za-z0-9_-]+|\"[^\"]*\"|'[^']*')(?:\s*\.\s*(?:[A-Za-z0-9_-]+|\"[^\"]*\"|'[^']*'))*)\s*=\s*(.*)$"
)
_TOML_PART_RE = re.compile(r"\s*(?:\"([^\"]*)\"|'([^']*)'|([A-Za-z0-9_-]+))\s*(?:\.|$)")
_TOML_STR_RE = re.compile(r"\"((?:[^\"\\]|\\.)*)\"|'([^']*)'")


def _toml_keys(text: str) -> Optional[Tuple[str, ...]]:
    parts, pos = [], 0
    while pos < len(text):
        m = _TOML_PART_RE.match(text, pos)
        if not m or m.end() == pos:
            return None
        parts.append(next(g for g in m.groups() if g is not None))
        pos = m.end()
    return tuple(parts) or None


def _bracket_balance(text: str) -> int:
    bal, quote, escaped = 0, "", False
    for ch in text:
        if escaped:
            escaped = False
        elif quote:
            if ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "#":
            break
        elif ch in "[{":
            bal += 1
        elif ch in "]}":
            bal -= 1
    return bal


def _toml_value(text: str) -> Any:
    text = text.strip()
    no_comment = text.split("#", 1)[0].strip() if not text.startswith(("\"", "'", "[", "{")) else text
    if no_comment in ("true", "false"):
        return no_comment == "true"
    if text.startswith(("\"", "'")) and not text.startswith(("\"\"\"", "'''")):
        m = _TOML_STR_RE.match(text)
        if m:
            return m.group(1).replace("\\\"", "\"").replace("\\\\", "\\") if m.group(1) is not None else m.group(2)
    if text.startswith("["):
        return [a if a else b for a, b in _TOML_STR_RE.findall(text)]
    if text.startswith("{"):
        return {"__keys__": re.findall(r"(?:^|[{,])\s*\"?([A-Za-z_][A-Za-z0-9_-]*)\"?\s*=", text)}
    return None


def parse_toml(text: str) -> List[TomlTable]:
    """Parse table headers and single-line boolean/string/list/inline-table assignments."""
    tables = [TomlTable((), False, -1)]
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        head = _TOML_HEAD_RE.match(line)
        if head and len(head.group(1)) == len(head.group(3)):
            keys = _toml_keys(head.group(2))
            if keys:
                tables.append(TomlTable(keys, len(head.group(1)) == 2, idx))
                idx += 1
                continue
        assign = _TOML_ASSIGN_RE.match(line)
        if assign and not line.lstrip().startswith("#"):
            keys = _toml_keys(assign.group(1))
            rest = assign.group(2)
            start_line = idx
            triple = next((q for q in ("\"\"\"", "'''") if rest.lstrip().startswith(q)), None)
            if triple:
                if rest.lstrip()[3:].find(triple) < 0:
                    idx += 1
                    while idx < len(lines) and triple not in lines[idx]:
                        idx += 1
            else:
                bal = _bracket_balance(rest)
                while bal > 0 and idx + 1 < len(lines):
                    idx += 1
                    rest += " " + lines[idx]
                    bal += _bracket_balance(lines[idx])
            if keys:
                key_name = ".".join(keys)
                tables[-1].values[key_name] = None if triple else _toml_value(rest)
                tables[-1].lines[key_name] = start_line
        idx += 1
    return tables


# --- Known projects ---

def _known_projects(claude: dict, codex: List[TomlTable]) -> List[Path]:
    paths_list: List[str] = [p for p in _dict(claude.get("projects")) if isinstance(p, str)]
    paths_list += [t.keys[1] for t in codex if len(t.keys) == 2 and t.keys[0] == "projects"]
    out, seen = [], set()
    for p_str in paths_list:
        if p_str in seen or (not p_str.startswith(("/", "~")) and not re.match(r"^[A-Za-z]:[\\/]", p_str)):
            continue
        seen.add(p_str)
        folder = Path(p_str).expanduser()
        try:
            if folder.is_dir():
                out.append(folder)
        except OSError:
            continue
    return out


# --- Claude Code ---

def _claude_plugin_meta(folder: Optional[Path]) -> Tuple[str, Optional[Dict[str, int]]]:
    if folder is None or not folder.is_dir():
        return "", None
    meta = _read_json(folder / ".claude-plugin" / "plugin.json") or _read_json(folder / "plugin.json")
    mcp_count = len(_dict(_read_json(folder / ".mcp.json").get("mcpServers"))) or len(_dict(meta.get("mcpServers")))
    try:
        cmd_count = len(list((folder / "commands").glob("*.md"))) if (folder / "commands").is_dir() else 0
    except OSError:
        cmd_count = 0
    declared = meta.get("hooks")
    if isinstance(declared, dict):
        hooks = _dict(declared.get("hooks")) or declared
    else:
        hpath = folder / "hooks" / "hooks.json"
        if isinstance(declared, str) and declared.strip():
            requested = folder / declared.strip()
            try:
                requested.resolve().relative_to(folder.resolve())
                hpath = requested
            except (OSError, ValueError):
                pass
        parsed_hooks = _read_json(hpath)
        hooks = _dict(parsed_hooks.get("hooks")) or {k: v for k, v in parsed_hooks.items() if isinstance(v, list)}
    skills = _skills_in(folder / "skills")
    provides = {
        "mcps": mcp_count,
        "skills": len(skills),
        "commands": cmd_count,
        "hooks": len(hooks),
        "skill_bytes": sum(_skill_bytes(n, m) for n, _, m in skills),
        "session_start": 1 if "SessionStart" in hooks else 0,
    }
    return _clean_desc(meta.get("description")), provides


def _claude_code(home: Path, env: Dict[str, str], warnings: List[str]) -> Tuple[List[Extension], dict]:
    base = _expand("${CLAUDE_CONFIG_DIR:~/.claude}", home, env)
    settings_path = base / "settings.json"
    settings = _read_json(settings_path, warnings, home)
    state_path = (base if env.get("CLAUDE_CONFIG_DIR") else home) / ".claude.json"
    state = _read_json(state_path, warnings, home)
    items: List[Extension] = []

    enabled = _dict(settings.get("enabledPlugins"))
    installed = _dict(_read_json(base / "plugins" / "installed_plugins.json").get("plugins"))
    for name in sorted(set(enabled) | set(installed)):
        folder = None
        for entry in _list(installed.get(name)):
            raw_path = _dict(entry).get("installPath")
            if isinstance(raw_path, str) and raw_path:
                folder = Path(raw_path)
        short, _, store = name.partition("@")
        if folder is None and store == "synced":
            found = sorted((base / "plugins" / "synced").glob("*/" + short)) if (base / "plugins" / "synced").is_dir() else []
            folder = found[0] if found else None
        desc, provides = _claude_plugin_meta(folder)
        cmds = [] if store == "synced" else [
            {"text": "To scope to one project, first uninstall globally with", "command": "claude plugin uninstall " + _quote_arg(name)},
            {"text": "then install inside that project directory with", "command": "claude plugin install %s --scope project" % _quote_arg(name)},
        ]
        items.append(Extension(
            id=_ext_id(CLAUDE, PLUGIN, "", name), agent=CLAUDE, kind=PLUGIN, name=name, title=short,
            description=desc, enabled=enabled.get(name) is True, provides=provides,
            source_label="From your claude.ai account" if store == "synced" else ("From %s marketplace" % store if store else ""),
            config_file=_display_path(settings_path, home), toggleable=True, commands=cmds,
            effect="Takes effect in your next Claude Code session or after /reload-plugins.",
            recipe=("json", settings_path, ("enabledPlugins", name)),
        ))

    overrides = _dict(settings.get("skillOverrides"))
    for name, folder, meta in _skills_in(base / "skills"):
        sk = _make_skill(CLAUDE, name, folder, meta, home)
        sk.enabled = overrides.get(name) != "off"
        sk.toggleable = True
        sk.recipe = ("json", settings_path, ("skillOverrides", name))
        sk.commands = [{"text": "For a single project, move its folder into", "command": ".claude/skills/"}]
        items.append(sk)
    synced = base / "skills" / "synced"
    try:
        buckets = sorted(p for p in synced.iterdir() if p.is_dir() and not p.name.startswith(".")) if synced.is_dir() else []
    except OSError:
        buckets = []
    for bucket in buckets:
        for name, folder, meta in _skills_in(bucket):
            sk = _make_skill(CLAUDE, name, folder, meta, home)
            sk.id = _ext_id(CLAUDE, SKILL, "", "synced/" + name)
            sk.enabled = overrides.get(name) != "off"
            sk.source_label = "From your claude.ai account"
            sk.why_not = "Managed in your claude.ai account."
            items.append(sk)

    untouched_note = "Claude Code rewrites `.claude.json` while running, so Memboard only reads it."
    projects = _dict(state.get("projects"))
    for name, defn in sorted(_dict(state.get("mcpServers")).items()):
        srv = _make_mcp(CLAUDE, name, defn, state_path, home)
        srv.disabled_in = sorted(r for r, p in projects.items() if name in _list(_dict(p).get("disabledMcpServers")))
        srv.why_not = untouched_note
        srv.commands = [
            {"text": "To disable in a single project, run in that Claude Code session:", "command": "/mcp"},
            {"text": "To inspect configuration before scoping locally:", "command": "claude mcp get " + _quote_arg(name)},
            {"text": "remove from user scope with", "command": "claude mcp remove %s --scope user" % _quote_arg(name)},
            {"text": "and re-add inside the project directory with", "command": "claude mcp add --scope local %s …" % _quote_arg(name)},
        ]
        items.append(srv)
    for p_path, proj in sorted(projects.items()):
        for name, defn in sorted(_dict(_dict(proj).get("mcpServers")).items()):
            srv = _make_mcp(CLAUDE, name, defn, state_path, home, project=p_path)
            srv.enabled = name not in _list(_dict(proj).get("disabledMcpServers"))
            srv.why_not = untouched_note
            srv.commands = [{"text": "Toggle inside a Claude Code session in this project with", "command": "/mcp"}]
            items.append(srv)
    return items, state


def _claude_in_project(folder: Path, home: Path, global_items: List[Extension],
                       warnings: List[str]) -> List[Extension]:
    p_path = str(folder)
    items: List[Extension] = []
    shared = _read_json(folder / ".claude" / "settings.json", warnings, home)
    local = _read_json(folder / ".claude" / "settings.local.json", warnings, home)
    by_key = {(e.kind, e.name): e for e in global_items if e.agent == CLAUDE and e.scope == GLOBAL}

    rejected = set(_list(shared.get("disabledMcpjsonServers"))) | set(_list(local.get("disabledMcpjsonServers")))
    proj_mcp = folder / ".mcp.json"
    for name, defn in sorted(_dict(_read_json(proj_mcp, warnings, home).get("mcpServers")).items()):
        srv = _make_mcp(CLAUDE, name, defn, proj_mcp, home, project=p_path)
        srv.enabled = name not in rejected
        srv.source_label = "Project-scoped `.mcp.json`"
        srv.why_not = PROJECT_SCOPE_NOTE
        srv.commands = [{"text": "Inside a Claude Code session in this project, run", "command": "/mcp"}]
        items.append(srv)

    plugins = dict(_dict(shared.get("enabledPlugins")))
    plugins.update(_dict(local.get("enabledPlugins")))
    for name, val in sorted(plugins.items()):
        known = by_key.get((PLUGIN, name))
        if known is not None and val is False:
            if known.enabled:
                known.disabled_in.append(p_path)
            continue
        if known is not None and known.enabled:
            continue
        items.append(Extension(
            id=_ext_id(CLAUDE, PLUGIN, p_path, name), agent=CLAUDE, kind=PLUGIN, name=name,
            title=name.partition("@")[0], description=known.description if known else "",
            provides=known.provides if known else None, scope=PROJECT, project=p_path,
            enabled=val is True, config_file=_display_path(folder / ".claude", home),
            why_not=PROJECT_SCOPE_NOTE,
            commands=[{"text": "Inside a Claude Code session in this project, run", "command": "/plugin"}],
            effect=EFFECT_NOTE[CLAUDE],
        ))

    overrides = dict(_dict(shared.get("skillOverrides")))
    overrides.update(_dict(local.get("skillOverrides")))
    for name, val in sorted(overrides.items()):
        known = by_key.get((SKILL, name))
        if known is not None and val == "off" and known.enabled:
            known.disabled_in.append(p_path)
    for name, sfolder, meta in _skills_in(folder / ".claude" / "skills"):
        sk = _make_skill(CLAUDE, name, sfolder, meta, home, project=p_path)
        sk.enabled = overrides.get(name) != "off"
        sk.why_not = PROJECT_SCOPE_NOTE
        sk.commands = [{"text": "Inside a Claude Code session in this project, run", "command": "/skills"}]
        items.append(sk)
    return items


def _claude_app(home: Path, env: Dict[str, str], warnings: List[str]) -> Tuple[bool, List[Extension]]:
    if sys.platform == "darwin":
        fpath = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    elif sys.platform.startswith("win"):
        fpath = Path(env.get("APPDATA") or str(home / "AppData" / "Roaming")) / "Claude" / "claude_desktop_config.json"
    else:
        fpath = home / ".config" / "Claude" / "claude_desktop_config.json"
    if not fpath.is_file():
        return False, []
    items = []
    for name, defn in sorted(_dict(_read_json(fpath, warnings, home).get("mcpServers")).items()):
        srv = _make_mcp(CLAUDE_APP, name, defn, fpath, home)
        srv.why_not = "Claude desktop does not support disabling servers without removing them in Developer settings."
        items.append(srv)
    return True, items


# --- Codex ---

def _codex_plugin_desc(base: Path, short: str, store: str) -> str:
    folder = base / "plugins" / "cache" / store / short
    try:
        versions = sorted(p for p in folder.iterdir() if p.is_dir()) if store and folder.is_dir() else []
    except OSError:
        versions = []
    for ver in reversed(versions):
        meta = _read_json(ver / ".codex-plugin" / "plugin.json") or _read_json(ver / "plugin.json")
        if meta.get("description"):
            return _clean_desc(meta.get("description"))
    return ""


def _codex_from_toml(fpath: Path, home: Path, project: str = "") -> List[Extension]:
    raw = _read_raw(fpath)
    if raw is None:
        return []
    tables = parse_toml(raw.decode("utf-8", errors="replace"))
    items: List[Extension] = []
    env_vars_by_srv: Dict[str, List[str]] = {}
    for tbl in tables:
        if len(tbl.keys) == 3 and tbl.keys[0] == "mcp_servers" and tbl.keys[2] == "env":
            env_vars_by_srv[tbl.keys[1]] = sorted(tbl.values)
    for tbl in tables:
        if len(tbl.keys) != 2 or tbl.is_array or tbl.keys[0] not in ("plugins", "mcp_servers"):
            continue
        name = tbl.keys[1]
        enabled = tbl.values.get("enabled") is not False
        recipe = None if project else ("toml", fpath, tbl.keys)
        if tbl.keys[0] == "plugins":
            if name == "_default":
                continue
            short, _, store = name.partition("@")
            items.append(Extension(
                id=_ext_id(CODEX, PLUGIN, project, name), agent=CODEX, kind=PLUGIN, name=name, title=short,
                description=_codex_plugin_desc(fpath.parent, short, store) if not project else "",
                scope=PROJECT if project else GLOBAL, project=project, enabled=enabled,
                source_label="Bundled with Codex" if store.startswith("openai-") else ("From %s marketplace" % store if store else ""),
                config_file=_display_path(fpath, home), toggleable=recipe is not None,
                why_not=PROJECT_SCOPE_NOTE if project else "", effect=EFFECT_NOTE[CODEX], recipe=recipe,
            ))
            continue
        inline_env = _dict(tbl.values.get("env")).get("__keys__")
        srv = _make_mcp(
            CODEX, name, tbl.values, fpath, home, project=project,
            env_vars=sorted(set(env_vars_by_srv.get(name, []) + list(inline_env or []))),
        )
        srv.enabled = enabled
        srv.toggleable = recipe is not None
        srv.recipe = recipe
        srv.why_not = PROJECT_SCOPE_NOTE if project else ""
        if not project:
            srv.commands = [{"text": "For a single project, define it inside", "command": ".codex/config.toml"}]
        items.append(srv)
    return items


def _codex_disabled_skills(tables: List[TomlTable]) -> Tuple[set, set]:
    names: Dict[str, bool] = {}
    paths_map: Dict[str, bool] = {}
    for tbl in tables:
        if tbl.is_array and tbl.keys == ("skills", "config"):
            enabled = tbl.values.get("enabled") is not False
            if isinstance(tbl.values.get("name"), str):
                names[tbl.values["name"]] = enabled
            if isinstance(tbl.values.get("path"), str):
                paths_map[tbl.values["path"]] = enabled
    return {n for n, on in names.items() if not on}, {p for p, on in paths_map.items() if not on}


def _codex(home: Path, env: Dict[str, str]) -> Tuple[List[Extension], List[TomlTable]]:
    base = _expand("${CODEX_HOME:~/.codex}", home, env)
    fpath = base / "config.toml"
    raw = _read_raw(fpath)
    tables = parse_toml(raw.decode("utf-8", errors="replace")) if raw is not None else []
    items = _codex_from_toml(fpath, home)
    off_names, off_paths = _codex_disabled_skills(tables)
    for name, folder, meta in _skills_in(home / ".agents" / "skills"):
        sk = _make_skill(CODEX, name, folder, meta, home)
        sk.enabled = name not in off_names and str(folder / "SKILL.md") not in off_paths
        if raw is not None:
            sk.toggleable = True
            sk.recipe = ("toml-skill", fpath, str(folder / "SKILL.md"), name)
        else:
            sk.why_not = "Codex does not have a `config.toml` file yet to store disabled skills."
        items.append(sk)
    return items, tables


# --- Gemini CLI ---

def _gemini(home: Path, warnings: List[str]) -> List[Extension]:
    base = home / ".gemini"
    settings_path = base / "settings.json"
    settings = _read_json(settings_path, warnings, home)
    items: List[Extension] = []
    excluded = set(_list(_dict(settings.get("mcp")).get("excluded")))
    disabled_native = {
        n for n, v in _read_json(base / "mcp-server-enablement.json").items()
        if _dict(v).get("enabled") is False
    }
    for name, defn in sorted(_dict(settings.get("mcpServers")).items()):
        srv = _make_mcp(GEMINI, name, defn, settings_path, home)
        srv.enabled = name not in excluded and name.lower() not in disabled_native
        if name.lower() in disabled_native and name not in excluded:
            srv.why_not = "Disabled directly from Gemini CLI; re-enable from there."
            srv.commands = [{"text": "Enable with", "command": "gemini mcp enable " + _quote_arg(name)}]
        else:
            srv.toggleable = True
            srv.recipe = ("json-list", settings_path, ("mcp", "excluded"), name)
            srv.commands = [{
                "text": "To scope to one project, run inside that project:",
                "command": "gemini mcp add --scope project %s …" % _quote_arg(name),
            }]
        items.append(srv)

    disabled_skills = set(_list(_dict(settings.get("skills")).get("disabled")))
    seen = set()
    for folder in (home / ".agents" / "skills", base / "skills"):
        for name, sfolder, meta in _skills_in(folder):
            if name in seen:
                continue
            seen.add(name)
            sk = _make_skill(GEMINI, name, sfolder, meta, home)
            sk.enabled = name not in disabled_skills
            sk.toggleable = True
            sk.recipe = ("json-list", settings_path, ("skills", "disabled"), name)
            items.append(sk)

    try:
        installed = sorted(p for p in (base / "extensions").iterdir() if p.is_dir()) if (base / "extensions").is_dir() else []
    except OSError:
        installed = []
    for folder in installed:
        meta = _read_json(folder / "gemini-extension.json")
        if not meta:
            continue
        name = str(meta.get("name") or folder.name)
        items.append(Extension(
            id=_ext_id(GEMINI, PLUGIN, "", name), agent=GEMINI, kind=PLUGIN, name=name, title=name,
            description=_clean_desc(meta.get("description")), config_file=_display_path(folder, home),
            effect=EFFECT_NOTE[GEMINI],
            provides={
                "mcps": len(_dict(meta.get("mcpServers"))),
                "skills": len(_skills_in(folder / "skills")),
                "commands": 0,
                "hooks": 0,
            },
            why_not="Gemini CLI tracks extension activation state itself.",
            commands=[
                {"text": "Disable with", "command": "gemini extensions disable " + _quote_arg(name)},
                {"text": "and enable with", "command": "gemini extensions enable " + _quote_arg(name)},
            ],
        ))
    return items


# --- Scan all ---

def scan(home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> ExtensionState:
    """Scan installed agents for MCP servers, plugins, and skills. Read-only."""
    home = Path(home) if home is not None else Path.home()
    env = dict(os.environ) if env is None else env
    state = ExtensionState()
    present = {s["id"] for s in catalog() if _installed(s, home, env)}
    claude: dict = {}
    codex: List[TomlTable] = []
    if CLAUDE in present:
        items, claude = _claude_code(home, env, state.warnings)
        state.items += items
        state.agents.append({"id": CLAUDE, "name": NAMES[CLAUDE]})
        state.warnings.append("Cloud-synced connectors from claude.ai and plugin-bundled servers are not shown here.")
    has_app, app_items = _claude_app(home, env, state.warnings)
    if has_app:
        state.items += app_items
        state.agents.append({"id": CLAUDE_APP, "name": NAMES[CLAUDE_APP]})
    if CODEX in present:
        items, codex = _codex(home, env)
        state.items += items
        state.agents.append({"id": CODEX, "name": NAMES[CODEX]})
    if GEMINI in present:
        state.items += _gemini(home, state.warnings)
        state.agents.append({"id": GEMINI, "name": NAMES[GEMINI]})

    for folder in _known_projects(claude, codex):
        if _same_path(folder, home):
            continue
        p_path = str(folder)
        proj_items: List[Extension] = []
        if CLAUDE in present:
            proj_items += _claude_in_project(folder, home, state.items, state.warnings)
        if CODEX in present:
            proj_items += _codex_from_toml(folder / ".codex" / "config.toml", home, project=p_path)
        if GEMINI in present:
            gset = folder / ".gemini" / "settings.json"
            for name, defn in sorted(_dict(_read_json(gset, state.warnings, home).get("mcpServers")).items()):
                srv = _make_mcp(GEMINI, name, defn, gset, home, project=p_path)
                srv.why_not = PROJECT_SCOPE_NOTE
                proj_items.append(srv)
        shared_skills = _skills_in(folder / ".agents" / "skills")
        for agent in (CODEX, GEMINI):
            if agent in present:
                for name, sfolder, meta in shared_skills:
                    sk = _make_skill(agent, name, sfolder, meta, home, project=p_path)
                    sk.why_not = PROJECT_SCOPE_NOTE
                    proj_items.append(sk)
        if proj_items or any(p_path in e.disabled_in for e in state.items):
            state.projects.append({"path": p_path, "name": folder.name})
        state.items += proj_items
    return state


def to_data(home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> dict:
    """Return `scan()` serialized without internal mutation recipes."""
    state = scan(home, env)
    items = []
    for ext in state.items:
        row = dict(ext.__dict__)
        row.pop("recipe", None)
        items.append(row)
    return {"agents": state.agents, "projects": state.projects, "items": items, "warnings": state.warnings}


# --- Toggle ---

class ToggleError(Exception):
    pass


def _detect_indent(text: str):
    m = re.search(r"\n([ \t]+)\"", text)
    if not m:
        return 2
    return "\t" if m.group(1).startswith("\t") else len(m.group(1))


# `os.open` opens in text mode on Windows, where `os.write` would turn every `\n` into `\r\n` (and `\r\n` into
# `\r\r\n`). Binary mode writes the bytes exactly as given; the flag does not exist, and is not needed, elsewhere.
O_BINARY = getattr(os, "O_BINARY", 0)


def _save_with_backup(fpath: Path, before: bytes, after: bytes) -> Path:
    real = fpath.resolve()
    if real.read_bytes() != before:
        raise ToggleError("Config file changed on disk; try again.")
    mode = real.stat().st_mode & 0o777
    backup = real.with_name(real.name + BACKUP_SUFFIX)
    tmp = real.with_name(real.name + ".memboard-new")
    for dest, payload in ((backup, before), (tmp, after)):
        fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_BINARY, mode)
        try:
            os.write(fd, payload)
        finally:
            os.close(fd)
        if os.name != "nt":
            os.chmod(str(dest), mode)
    os.replace(str(tmp), str(real))
    return backup


def _edit_json(fpath: Path, key_path: Tuple[str, ...], value, remove_from_list: Optional[str] = None,
               add_to_list: Optional[str] = None) -> Optional[Path]:
    before = _read_raw(fpath)
    if before is None:
        raise ToggleError("Config file no longer exists.")
    try:
        text = before.decode("utf-8")
        orig = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        raise ToggleError("Config file could not be parsed as JSON; left untouched.")
    if not isinstance(orig, dict):
        raise ToggleError("Unexpected JSON structure; left untouched.")
    updated = copy.deepcopy(orig)
    node = updated
    for k in key_path[:-1]:
        if k not in node:
            node[k] = {}
        if not isinstance(node[k], dict):
            raise ToggleError("Unexpected JSON structure; left untouched.")
        node = node[k]
    leaf = key_path[-1]
    if add_to_list is not None or remove_from_list is not None:
        arr = node.get(leaf, [])
        if not isinstance(arr, list):
            raise ToggleError("Unexpected JSON array; left untouched.")
        target = remove_from_list if remove_from_list is not None else add_to_list
        arr = [item for item in arr if item != target]
        if add_to_list is not None:
            arr.append(add_to_list)
        node[leaf] = arr
    elif value is None:
        node.pop(leaf, None)
    else:
        node[leaf] = value
    if updated == orig:
        return None
    if {k: v for k, v in updated.items() if k != key_path[0]} != {k: v for k, v in orig.items() if k != key_path[0]}:
        raise ToggleError("Unexpected top-level diff; nothing written.")
    rendered = json.dumps(updated, ensure_ascii=False, indent=_detect_indent(text))
    if text.endswith("\n"):
        rendered += "\n"
    if "\r\n" in text:
        # Keep the file's own line endings: `json.dumps` always writes `\n`.
        rendered = rendered.replace("\n", "\r\n")
    return _save_with_backup(fpath, before, rendered.encode("utf-8"))


_ENABLED_LINE_RE = re.compile(r"^(\s*enabled\s*=\s*)(true|false)(\s*(?:#.*)?)$")


def _edit_toml(fpath: Path, keys: Tuple[str, ...], enable: bool) -> Optional[Path]:
    before = _read_raw(fpath)
    if before is None:
        raise ToggleError("Config file no longer exists.")
    try:
        text = before.decode("utf-8")
    except UnicodeDecodeError:
        raise ToggleError("Config file could not be decoded as UTF-8; left untouched.")
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(eol)
    tbl = next((t for t in parse_toml(text) if t.keys == tuple(keys) and not t.is_array), None)
    if tbl is None:
        raise ToggleError("Extension entry no longer present in config.")
    if (tbl.values.get("enabled") is not False) == enable:
        return None
    val = "true" if enable else "false"
    if "enabled" in tbl.lines:
        ln_no = tbl.lines["enabled"]
        m = _ENABLED_LINE_RE.match(lines[ln_no])
        if not m:
            raise ToggleError("Unexpected `enabled` line format; left untouched.")
        lines[ln_no] = m.group(1) + val + m.group(3)
    else:
        lines.insert(tbl.heading_line + 1, "enabled = " + val)
    after_text = eol.join(lines)
    check = next((t for t in parse_toml(after_text) if t.keys == tuple(keys) and not t.is_array), None)
    if check is None or (check.values.get("enabled") is not False) != enable:
        raise ToggleError("Verification after edit failed; nothing written.")
    return _save_with_backup(fpath, before, after_text.encode("utf-8"))


def _edit_codex_skill(fpath: Path, skill_path: str, name: str, enable: bool) -> Optional[Path]:
    before = _read_raw(fpath)
    if before is None:
        raise ToggleError("Config file no longer exists.")
    try:
        text = before.decode("utf-8")
    except UnicodeDecodeError:
        raise ToggleError("Config file could not be decoded as UTF-8; left untouched.")

    def is_disabled(tables: List[TomlTable]) -> bool:
        off_names, off_paths = _codex_disabled_skills(tables)
        return name in off_names or skill_path in off_paths

    tables = parse_toml(text)
    if is_disabled(tables) != enable:
        return None
    eol = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(eol)
    mine = [
        t for t in tables if t.is_array and t.keys == ("skills", "config")
        and (t.values.get("path") == skill_path or t.values.get("name") == name)
    ]
    to_edit = [t for t in mine if t.values.get("enabled") is False] if enable else mine[-1:]
    val = "true" if enable else "false"
    inserted = 0
    for tbl in sorted(to_edit, key=lambda t: t.heading_line):
        if "enabled" in tbl.lines:
            ln_no = tbl.lines["enabled"] + inserted
            m = _ENABLED_LINE_RE.match(lines[ln_no])
            if not m:
                raise ToggleError("Unexpected `enabled` line format; left untouched.")
            lines[ln_no] = m.group(1) + val + m.group(3)
        else:
            lines.insert(tbl.heading_line + 1 + inserted, "enabled = " + val)
            inserted += 1
    if not to_edit:
        while lines and not lines[-1].strip():
            lines.pop()
        lines += ["", "[[skills.config]]", "path = " + json.dumps(skill_path, ensure_ascii=False), "enabled = false", ""]
    after_text = eol.join(lines)
    if is_disabled(parse_toml(after_text)) == enable:
        raise ToggleError("Verification after edit failed; nothing written.")
    return _save_with_backup(fpath, before, after_text.encode("utf-8"))


def toggle(ext_id: str, enable: bool, home: Optional[Path] = None,
           env: Optional[Dict[str, str]] = None) -> Tuple[bool, str]:
    """Enable or disable an extension by ID. Returns `(ok, message)`."""
    home = Path(home) if home is not None else Path.home()
    ext = next((e for e in scan(home, env).items if e.id == ext_id), None)
    if ext is None:
        return False, "Extension not found among installed items."
    label = "%s (%s, %s)" % (ext.title, ext.kind, NAMES.get(ext.agent, ext.agent))
    if not ext.toggleable or ext.recipe is None:
        return False, "%s cannot be toggled here. %s" % (label, ext.why_not)
    if ext.enabled == bool(enable):
        return True, "%s is already %s." % (label, "enabled" if enable else "disabled")
    recipe = ext.recipe
    try:
        if recipe[0] == "toml":
            backup = _edit_toml(recipe[1], recipe[2], bool(enable))
        elif recipe[0] == "toml-skill":
            backup = _edit_codex_skill(recipe[1], recipe[2], recipe[3], bool(enable))
        elif recipe[0] == "json-list":
            backup = _edit_json(
                recipe[1], recipe[2], None,
                remove_from_list=recipe[3] if enable else None,
                add_to_list=None if enable else recipe[3],
            )
        elif recipe[2][0] == "skillOverrides":
            backup = _edit_json(recipe[1], recipe[2], None if enable else "off")
        else:
            backup = _edit_json(recipe[1], recipe[2], bool(enable))
    except ToggleError as err:
        return False, str(err)
    except OSError:
        return False, "Could not write config file; left unchanged."
    msg = "%s %s. %s" % (label, "enabled" if enable else "disabled", ext.effect)
    if backup is not None:
        msg += " Backup: %s" % _display_path(backup, home)
    return True, msg


# --- CLI text formatting ---

def format_plain(state: ExtensionState, home: Path) -> str:
    if not state.items:
        return "No MCP servers, plugins, or skills found for installed agents."
    out: List[str] = []
    kind_labels = {MCP: "MCP servers", PLUGIN: "Plugins", SKILL: "Skills"}
    for agent in state.agents:
        out += [agent["name"], ""]
        for kind in (MCP, PLUGIN, SKILL):
            rows = [e for e in state.items if e.agent == agent["id"] and e.kind == kind]
            if not rows:
                continue
            out.append("  " + kind_labels[kind])
            for e in rows:
                where = "global" if e.scope == GLOBAL else "project: " + _display_path(Path(e.project), home)
                flag = "enabled" if e.enabled else "disabled"
                if e.disabled_in:
                    flag += ", disabled in %d project(s)" % len(e.disabled_in)
                out.append("    %s · %s · %s%s" % (e.title, where, flag, "" if e.toggleable else " · read-only"))
                out.append("      " + _quote_arg(e.id))
            out.append("")
    for warn in state.warnings:
        out.append("Warning: " + warn)
    out.append("To toggle: `memboard extensions disable <id>` or `enable`.")
    return "\n".join(out)
