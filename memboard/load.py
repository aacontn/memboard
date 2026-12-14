"""Inspect everything an agent loads at session start besides instruction files and Memboard memory.

Includes built-in system prompts (and custom overrides), automatic agent memories, skill summaries,
subagents, connected MCP servers, and SessionStart hooks. Never reads session conversation messages.
Read-only; secrets are redacted.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import redact
from .extensions import (
    CLAUDE, CODEX, GEMINI, GLOBAL, MCP, PLUGIN, SKILL, Extension, ExtensionState,
    _dict, _display_path, _read_json, _read_raw, _skill_bytes, parse_toml,
)
from .instructions import _expand

BUILTIN, ADDED = "builtin", "added"
TEXT_CAP = 256 * 1024
CLAUDE_MEMORY_LINES = 200
CLAUDE_MEMORY_BYTES = 25 * 1024
RECORD_CAP = 2 * 1024 * 1024


def _part(key: str, group: str, name: str, **extra: Any) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "key": key,
        "group": group,
        "name": name,
        "where": "",
        "bytes": None,
        "text": "",
        "description": "",
        "points": [],
        "commands": [],
        "items": [],
        "note": "",
        "warning": "",
        "source": "",
    }
    item.update(extra)
    return item


def _read_text(path: Path) -> Optional[Dict[str, Any]]:
    raw = _read_raw(path)
    if raw is None:
        return None
    cleaned = redact.redact(raw[:TEXT_CAP].decode("utf-8", errors="replace"))[0]
    return {"text": cleaned, "bytes": len(raw), "lines": len(raw.decode("utf-8", errors="replace").splitlines())}


def _frontmatter(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}
    try:
        with open(str(path), encoding="utf-8", errors="replace") as fh:
            lines = fh.read(16384).splitlines()
    except OSError:
        return {}
    if not lines or lines[0].strip() != "---":
        return {}
    fields: Dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line and not line.startswith((" ", "\t")):
            k, _, v = line.partition(":")
            fields[k.strip()] = v.strip().strip("\"'")
    return fields


def _active_global(state: ExtensionState, agent: str, kind: str) -> List[Extension]:
    return [e for e in state.items if e.agent == agent and e.kind == kind and e.scope == GLOBAL and e.enabled]


def _skills_part(state: ExtensionState, agent: str, where: str,
                 extra: Optional[List[Dict[str, Any]]] = None, source: str = "") -> Optional[Dict[str, Any]]:
    skills = _active_global(state, agent, SKILL)
    rows = [{"name": s.title, "bytes": s.bytes} for s in sorted(skills, key=lambda s: (-s.bytes, s.title.lower()))]
    rows += extra or []
    if not rows:
        return None
    count = len(skills) + sum(int(x.get("count", 0)) for x in extra or [])
    disabled = len([e for e in state.items if e.agent == agent and e.kind == SKILL and e.scope == GLOBAL and not e.enabled])
    points = ["Disabled skills take zero tokens." + (" (%d disabled)" % disabled if disabled else "")]
    return _part(
        "skills", ADDED, "Enabled skills (%d)" % count, where=where,
        bytes=sum(int(x.get("bytes") or 0) for x in rows),
        description=(
            "Each enabled skill injects its name and description so the agent knows when to activate it. "
            "The body of SKILL.md is only read when invoked."
        ),
        points=points, items=rows, items_title="Size per skill (name + description)",
        go_to="connectors", source=source,
    )


def _mcp_part(state: ExtensionState, agent: str, note: str = "", source: str = "") -> Optional[Dict[str, Any]]:
    servers = _active_global(state, agent, MCP)
    if not servers:
        return None
    return _part(
        "mcps", ADDED, "Enabled MCP servers (%d)" % len(servers), where="Reported by each server",
        description=(
            "Each connected MCP server advertises its tool schemas and instructions when the session starts. "
            "Payload size comes from the live server response rather than a static file on disk."
        ),
        points=[note] if note else [],
        items=[{"name": s.title, "note": s.detail} for s in sorted(servers, key=lambda s: s.title.lower())],
        items_title="Enabled globally", go_to="connectors", source=source,
    )


# --- Claude Code ---

def _claude_parts(home: Path, env: Dict[str, str], state: ExtensionState) -> List[Dict[str, Any]]:
    base = _expand("${CLAUDE_CONFIG_DIR:~/.claude}", home, env)
    settings = _read_json(base / "settings.json")
    out = [_part(
        "prompt", BUILTIN, "Claude Code system prompt", where="Built into binary", note="Unpublished",
        description=(
            "Core system instructions shipped inside Claude Code covering behavior, tool usage, and tone. "
            "Not stored as an editable file on disk."
        ),
        points=["You can inspect exact token usage inside a live Claude Code session."],
        commands=[
            {"text": "Show token breakdown inside a session:", "command": "/context"},
            {"text": "Append custom system text at startup without replacing it:", "command": "claude --append-system-prompt \"…\""},
        ],
        source="https://code.claude.com/docs/en/context-window",
    )]

    style = settings.get("outputStyle")
    if isinstance(style, str) and style.strip() and style.strip().lower() != "default":
        found = None
        try:
            files = sorted((base / "output-styles").glob("*.md")) if (base / "output-styles").is_dir() else []
        except OSError:
            files = []
        for fpath in files:
            if style.strip().lower() in (fpath.stem.lower(), _frontmatter(fpath).get("name", "").lower()):
                found = fpath
                break
        loaded = _read_text(found) if found else None
        if loaded:
            out.append(_part(
                "style", BUILTIN, "Output style: " + style.strip(), where=_display_path(found, home),
                bytes=loaded["bytes"], text=loaded["text"],
                description="Custom output style appended to Claude Code's system prompt.",
                source="https://code.claude.com/docs/en/output-styles",
            ))
        else:
            out.append(_part(
                "style", BUILTIN, "Output style: " + style.strip(), where="Built into binary",
                description="Built-in Claude Code output style.",
                commands=[{"text": "Change inside a session with", "command": "/config"}],
                source="https://code.claude.com/docs/en/output-styles",
            ))

    auto_dir = settings.get("autoMemoryDirectory")
    if isinstance(auto_dir, str) and auto_dir.strip():
        idx_path = (home / auto_dir.strip()[2:] if auto_dir.startswith("~") else Path(auto_dir.strip()).expanduser()) / "MEMORY.md"
        loaded = _read_text(idx_path)
        if loaded:
            over = loaded["lines"] > CLAUDE_MEMORY_LINES or loaded["bytes"] > CLAUDE_MEMORY_BYTES
            out.append(_part(
                "auto-memory", ADDED, "Claude Code auto memory", where=_display_path(idx_path, home),
                bytes=min(loaded["bytes"], CLAUDE_MEMORY_BYTES), text=loaded["text"],
                description=(
                    "Automatic notes Claude Code maintains across sessions. At startup it loads the first "
                    "200 lines or 25 KB of MEMORY.md."
                ),
                warning=(
                    "Auto memory has %d lines (%.1f KB); Claude Code only loads the first 200 lines or 25 KB."
                    % (loaded["lines"], loaded["bytes"] / 1024.0)
                ) if over else "",
                text_title="MEMORY.md index", source="https://code.claude.com/docs/en/memory",
            ))
    else:
        out.append(_part(
            "auto-memory", ADDED, "Claude Code auto memory",
            where="~/.claude/projects/<project>/memory/MEMORY.md", note="One per project",
            description="Per-project notes maintained by Claude Code (first 200 lines or 25 KB loaded at startup).",
            source="https://code.claude.com/docs/en/memory",
        ))

    plugins = _active_global(state, CLAUDE, PLUGIN)
    from_plugins = [
        {"name": "%d skill(s) from %s" % (p.provides["skills"], p.title),
         "bytes": p.provides.get("skill_bytes", 0), "count": p.provides["skills"]}
        for p in plugins if p.provides and p.provides.get("skills")
    ]
    skills = _skills_part(state, CLAUDE, _display_path(base / "skills", home), from_plugins,
                          "https://code.claude.com/docs/en/skills")
    if skills:
        skills["points"].append("Claude Code truncates the skills list if it exceeds the budget.")
        out.append(skills)

    subagents = []
    try:
        afiles = sorted((base / "agents").glob("*.md")) if (base / "agents").is_dir() else []
    except OSError:
        afiles = []
    for fpath in afiles:
        meta = _frontmatter(fpath)
        sname = meta.get("name") or fpath.stem
        subagents.append({"name": sname, "bytes": _skill_bytes(sname, meta)})
    if subagents:
        out.append(_part(
            "subagents", ADDED, "Custom subagents (%d)" % len(subagents), where=_display_path(base / "agents", home),
            bytes=sum(s["bytes"] for s in subagents), items=sorted(subagents, key=lambda s: -s["bytes"]),
            description="Subagent names and descriptions loaded into the main session; full bodies load on delegation.",
            source="https://code.claude.com/docs/en/sub-agents",
        ))

    plugin_mcps = sum(p.provides.get("mcps", 0) for p in plugins if p.provides)
    mcps = _mcp_part(
        state, CLAUDE,
        "Additional MCP tools come from your claude.ai account and %d plugin-bundled server(s)." % plugin_mcps,
        "https://code.claude.com/docs/en/mcp",
    )
    if mcps:
        out.append(mcps)

    hooks = [{"name": "Plugin " + p.title} for p in plugins if p.provides and p.provides.get("session_start")]
    if "SessionStart" in _dict(settings.get("hooks")):
        hooks.append({"name": "User settings", "note": _display_path(base / "settings.json", home)})
    if hooks:
        out.append(_part(
            "session-start", ADDED, "SessionStart hooks (%d)" % len(hooks),
            where="Executed dynamically on startup", items=hooks, items_title="Sources",
            description="Programs executed when starting a session whose stdout (up to 10,000 chars) enters context.",
            points=["Disabling a plugin removes its hooks."], go_to="connectors",
            source="https://code.claude.com/docs/en/hooks",
        ))
    return out


# --- Codex ---

def _config_rel_path(val: str, base: Path, home: Path) -> Path:
    val = val.strip()
    if val.startswith("~"):
        return home / val[1:].lstrip("/")
    return Path(val) if Path(val).is_absolute() else base / val


def _codex_last_session_prompt(base: Path) -> Optional[Dict[str, Any]]:
    try:
        files = sorted((base / "sessions").glob("*/*/*/rollout-*.jsonl"))
    except OSError:
        return None
    if not files:
        return None
    latest = files[-1]
    try:
        with open(str(latest), "rb") as fh:
            line = fh.readline(RECORD_CAP)
    except OSError:
        return None
    if not line.endswith(b"\n") and len(line) >= RECORD_CAP:
        return None
    try:
        rec = json.loads(line.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    payload = _dict(_dict(rec).get("payload")) if _dict(rec).get("type") == "session_meta" else {}
    base_inst = _dict(payload.get("base_instructions"))
    text = base_inst.get("text")
    if not isinstance(text, str) or not text.strip():
        return None
    prov = _dict(base_inst.get("provenance"))
    model = prov.get("model") if prov.get("type") == "model" and isinstance(prov.get("model"), str) else ""
    version = payload.get("cli_version") if isinstance(payload.get("cli_version"), str) else ""
    day = "-".join(latest.parts[-4:-1])
    return {
        "text": redact.redact(text[:TEXT_CAP])[0],
        "bytes": len(text.encode("utf-8")),
        "lines": len(text.splitlines()),
        "day": day if len(day) == 10 else "",
        "model": model[:60],
        "version": version[:20],
    }


def _codex_parts(home: Path, env: Dict[str, str], state: ExtensionState, session: bool = False) -> List[Dict[str, Any]]:
    base = _expand("${CODEX_HOME:~/.codex}", home, env)
    cfg_path = base / "config.toml"
    raw = _read_raw(cfg_path)
    tables = parse_toml(raw.decode("utf-8", errors="replace")) if raw is not None else []
    root = tables[0] if tables else None
    vals = root.values if root else {}
    lines_map = root.lines if root else {}
    inspect_cmds = [{"text": "Inspect the full prompt input Codex sends:", "command": "codex debug prompt-input"}]
    out = []

    custom = vals.get("model_instructions_file")
    loaded = _read_text(_config_rel_path(custom, base, home)) if isinstance(custom, str) and custom.strip() else None
    if loaded:
        out.append(_part(
            "prompt", BUILTIN, "Codex system prompt (custom)", where=_display_path(_config_rel_path(custom, base, home), home),
            bytes=loaded["bytes"], text=loaded["text"], note="Replaces built-in prompt",
            description="Custom system prompt file configured in Codex settings.",
            commands=inspect_cmds, source="https://developers.openai.com/codex/config-reference",
        ))
    else:
        sent = _codex_last_session_prompt(base) if session else None
        public_note = "Open-source prompt published under github.com/openai/codex (`codex-rs/core`)."
        desc = "Built-in Codex system prompt tailored to the active model."
        if sent:
            meta_str = " · ".join(x for x in (sent["day"], sent["model"], "Codex " + sent["version"] if sent["version"] else "") if x)
            out.append(_part(
                "prompt", BUILTIN, "Codex system prompt",
                where="Latest Codex session" + (" · " + sent["day"] if sent["day"] else ""),
                bytes=sent["bytes"], text=sent["text"], note="Captured from latest session",
                description=desc + (" (" + meta_str + ")" if meta_str else "") + ".",
                points=["Memboard read only the first `session_meta` header line (never conversation messages).", public_note],
                text_title="System prompt sent", commands=inspect_cmds,
                source="https://developers.openai.com/codex/cli/reference",
            ))
        elif session:
            out.append(_part(
                "prompt", BUILTIN, "Codex system prompt", where="Built into binary", note="Open source",
                description=desc,
                points=[public_note, "Reading latest Codex session is enabled, but no matching session header was found."],
                commands=inspect_cmds, source="https://developers.openai.com/codex/cli/reference",
            ))
        else:
            out.append(_part(
                "prompt", BUILTIN, "Codex system prompt", where="Built into binary", note="Open source",
                description=desc,
                points=[public_note, "Enable `rules.codex_session` in Settings to inspect the first metadata line of your latest session."],
                go_to="settings", commands=inspect_cmds, source="https://developers.openai.com/codex/cli/reference",
            ))

    extra = vals.get("developer_instructions")
    if isinstance(extra, str) and extra.strip():
        out.append(_part(
            "extra", BUILTIN, "Extra `developer_instructions`", where=_display_path(cfg_path, home),
            bytes=len(extra.encode("utf-8")), text=redact.redact(extra)[0],
            description="Additional instructions defined in Codex config and prepended to every session.",
            source="https://developers.openai.com/codex/config-reference",
        ))
    elif "developer_instructions" in lines_map:
        out.append(_part(
            "extra", BUILTIN, "Extra `developer_instructions`", where=_display_path(cfg_path, home),
            description="Multiline `developer_instructions` present in Codex config.",
            source="https://developers.openai.com/codex/config-reference",
        ))

    skills = _skills_part(state, CODEX, "~/.agents/skills", source="https://developers.openai.com/codex/skills")
    if skills:
        skills["points"].append("Codex truncates skill descriptions if the list exceeds 2% of context.")
        out.append(skills)

    features = next((t for t in tables if t.keys == ("features",) and not t.is_array), None)
    if features is not None and features.values.get("memories") is True:
        mdir = base / "memories" if (base / "memories").is_dir() else base / "memories_v2"
        out.append(_part(
            "auto-memory", ADDED, "Codex memories", where=_display_path(mdir, home),
            description="Codex built-in cross-session memories feature is enabled in config.",
            source="https://developers.openai.com/codex/memories",
        ))

    mcps = _mcp_part(state, CODEX, source="https://developers.openai.com/codex/mcp")
    if mcps:
        out.append(mcps)
    return out


# --- Gemini CLI ---

def _gemini_parts(home: Path, env: Dict[str, str], state: ExtensionState) -> List[Dict[str, Any]]:
    base = home / ".gemini"
    dump_cmds = [
        {"text": "Write the default prompt to .gemini/system.md in your current folder:", "command": "GEMINI_WRITE_SYSTEM_MD=1 gemini"},
        {"text": "Inspect loaded instructions and memory inside a session:", "command": "/memory show"},
    ]
    source_url = "https://geminicli.com/docs/cli/system-prompt/"
    out = []

    req = str(env.get("GEMINI_SYSTEM_MD") or "").strip()
    override = req.lower() not in ("", "0", "false")
    custom_path = None
    if override and req.lower() not in ("1", "true"):
        custom_path = _config_rel_path(req, Path.cwd(), home)
    elif (base / "system.md").is_file():
        custom_path = base / "system.md"
    loaded = _read_text(custom_path) if custom_path else None
    if loaded:
        out.append(_part(
            "prompt", BUILTIN,
            "Gemini CLI system prompt (custom)" if override else "Saved system prompt file",
            where=_display_path(custom_path, home), bytes=loaded["bytes"] if override else None,
            text=loaded["text"], note="Replaces built-in prompt" if override else "Inactive",
            description=(
                "Gemini CLI overrides its built-in system prompt with this file." if override
                else "Saved system prompt file on disk (only active when `GEMINI_SYSTEM_MD` is set)."
            ),
            commands=dump_cmds, text_title="Prompt contents", source=source_url,
        ))
    else:
        out.append(_part(
            "prompt", BUILTIN, "Gemini CLI system prompt", where="Built into binary", note="Exportable",
            description="Built-in system instructions shipped inside Gemini CLI.",
            points=[
                "Published open-source at github.com/google-gemini/gemini-cli (`packages/core/src/prompts`)."
            ] + (["Configured to read per-folder `.gemini/system.md`."] if override else []),
            commands=dump_cmds, source=source_url,
        ))

    skills = _skills_part(state, GEMINI, "~/.agents/skills", source="https://geminicli.com/docs/cli/skills/")
    if skills:
        out.append(skills)

    ext_ctx = []
    try:
        folders = sorted(p for p in (base / "extensions").iterdir() if p.is_dir()) if (base / "extensions").is_dir() else []
    except OSError:
        folders = []
    for folder in folders:
        meta = _read_json(folder / "gemini-extension.json")
        if not meta:
            continue
        ctx_name = meta.get("contextFileName")
        fpath = folder / (ctx_name if isinstance(ctx_name, str) and ctx_name.strip() else "GEMINI.md")
        raw = _read_raw(fpath)
        if raw is not None:
            ext_ctx.append({"name": str(meta.get("name") or folder.name), "bytes": len(raw), "note": _display_path(fpath, home)})
    if ext_ctx:
        out.append(_part(
            "extensions", ADDED, "Extension context files (%d)" % len(ext_ctx),
            where=_display_path(base / "extensions", home), bytes=sum(c["bytes"] for c in ext_ctx),
            items=sorted(ext_ctx, key=lambda c: -c["bytes"]), items_title="Bytes per extension",
            description="Instruction files bundled with installed Gemini CLI extensions.",
            source="https://geminicli.com/docs/extensions/reference/",
        ))

    mcps = _mcp_part(
        state, GEMINI, "Gemini CLI loads full schemas for each enabled MCP tool at startup.",
        "https://geminicli.com/docs/tools/mcp-server/",
    )
    if mcps:
        out.append(mcps)
    return out


def parts(state: ExtensionState, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
          codex_session: bool = False) -> Dict[str, List[Dict[str, Any]]]:
    """Return startup payload parts per installed agent without mutating files."""
    home = Path(home) if home is not None else Path.home()
    env = dict(os.environ) if env is None else env
    out: Dict[str, List[Dict[str, Any]]] = {}
    present = {a["id"] for a in state.agents}
    for agent, reader in ((CLAUDE, _claude_parts), (CODEX, _codex_parts), (GEMINI, _gemini_parts)):
        if agent not in present:
            continue
        try:
            out[agent] = _codex_parts(home, env, state, codex_session) if agent == CODEX else reader(home, env, state)
        except Exception:
            out[agent] = []
    return out
