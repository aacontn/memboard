"""SessionStart / SessionEnd / PreCompact hook runner and Claude Code hook installer.

`on_start` builds the startup prompt injected into Claude Code (`memboard resume --hook`): active work
handoff, folder context (`context.py`), and the memory index (`Always read` pages marked clearly).
`install` and `uninstall` safely update `~/.claude/settings.json` with a `.memboard-before` backup.
"""
from __future__ import annotations

import copy
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import handoff, layout
from . import page as pg
from .instructions import expand_path

AGENT = "claude-code"
EVENT = "SessionStart"
MARKER = "resume --hook"
LEGACY_MARKER = "retomar --gancho"
TIMEOUT = 10
CAPTURE_EVENTS = ("SessionEnd", "PreCompact")
CAPTURE_MARKER = "capture --hook"
LEGACY_CAPTURE_MARKER = "capturar --gancho"
HANDOFF_CAP = 5000
COMPACT_SOURCE = "compact"
DEFAULT_DAYS = 30
TOTAL_LIMIT = 9000
SEP = "\n\n"

_UNSAFE_CHARS = '"$`\\\n\r'


class HookError(Exception):
    pass


def _quote_cmd(command: str) -> str:
    command = (command or "memboard").strip()
    return '"%s"' % command if " " in command and not command.startswith('"') else command


def _folder_from(payload: Mapping[str, Any], env: Optional[Mapping[str, str]]) -> Path:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip() and os.path.isabs(cwd) and os.path.isdir(cwd):
        return Path(cwd)
    return handoff.current_dir(env)


def _handoff_days(memory: Path) -> int:
    try:
        from . import config
        return max(int(config.get(memory, "handoff.days")), 0)
    except Exception:
        return DEFAULT_DAYS


def on_start(memory: Path, payload: Optional[Mapping[str, Any]] = None, command: str = "memboard",
             agent: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
             now: Optional[datetime] = None) -> str:
    """Assemble startup context (handoff, compaction reminder, folder context, index) under `TOTAL_LIMIT`."""
    payload = payload if isinstance(payload, Mapping) else {}
    folder = _folder_from(payload, env)
    compacted = payload.get("source") == COMPACT_SOURCE
    parts: List[str] = []
    h_block = _handoff_block(memory, folder, compacted, command, agent, now)
    if h_block:
        parts.append(h_block)
    if compacted:
        parts.append(_ask_note(command, agent))
    remaining = TOTAL_LIMIT - len(SEP.join(parts)) - (len(SEP) if parts else 0)
    ctx = _folder_context(memory, folder, remaining, env, now)
    if ctx:
        parts.append(ctx)
    remaining = TOTAL_LIMIT - len(SEP.join(parts)) - (len(SEP) if parts else 0)
    idx = _index_block(memory, remaining, command)
    if idx:
        parts.append(idx)
    return SEP.join(parts)


def _index_block(memory: Path, remaining: int, command: str) -> str:
    try:
        from . import proposals
        try:
            waiting = set(proposals.pending_always_read(memory))
        except Exception:
            waiting = set()
        idx = pg.read_index(memory)
        idx_name = layout.index_path(memory).name
        pages_name = layout.pages_dir(memory).name
        head = (
            "Memboard — memory index (already loaded, no need to open %s). Open pages under %s/%s/<name>.md, "
            "or search with %s search <words>."
            % (idx_name, _display_path(memory), pages_name, _quote_cmd(command))
        )
        long_parts: List[str] = [head]
        short_parts: List[str] = [head]
        any_entries = False
        for title, lines in idx.sections:
            entries = []
            for line in lines:
                m = pg._INDEX_LINE_RE.match(line)
                if m:
                    name = m.group(1).strip()
                    summary = m.group(2).split(" · ")[0].strip()
                    entries.append((name, summary))
            if not entries:
                continue
            any_entries = True
            heading = "## %s\n" % title
            if pg.is_always_read(title):
                heading = "## %s (open these before any task)\n" % title
            long_parts.append(heading + "\n".join("- [[%s]] — %s" % (n, s) if s else "- [[%s]]" % n for n, s in entries))
            compact_inline = ", ".join("[[%s]]" % n for n, _ in entries if n not in waiting)
            with_summary = ["- [[%s]] — %s" % (n, s) if s else "- [[%s]]" % n for n, s in entries if n in waiting]
            short_parts.append(heading + "\n".join(([compact_inline] if compact_inline else []) + with_summary))
        if not any_entries:
            return ""
        for candidate in (long_parts, short_parts):
            text = SEP.join(candidate)
            if len(text) <= remaining:
                return text
        return ""
    except Exception:
        return ""


def _display_path(path: Path) -> str:
    home_str = str(Path.home())
    text = str(path)
    return "~" + text[len(home_str):] if text == home_str or text.startswith(home_str + os.sep) else text


def _ask_note(command: str, agent: Optional[str]) -> str:
    cmd = _quote_cmd(command)
    author = agent or "<your-agent-slug>"
    return (
        "Memboard — conversation just compacted: if any decision or new fact is not yet in memory, record it now: "
        "%s note <page> --author %s --why \"<what changed>\" --file <path>. If unsure, propose instead: "
        "%s propose --from %s --file <path>." % (cmd, author, cmd, author)
    )


def _folder_context(memory: Path, folder: Path, remaining: int, env: Optional[Mapping[str, str]],
                    now: Optional[datetime]) -> str:
    try:
        from . import config, context
        env_dict = dict(env) if env is not None else None
        budget = min(max(int(config.get(memory, "context.max_chars", None, env_dict)), 0), remaining)
        if budget <= 0:
            return ""
        return context.build(memory, folder, max_chars=budget, today=(now or datetime.now()).date(), env=env_dict).text
    except Exception:
        return ""


def _handoff_block(memory: Path, folder: Path, compacted: bool, command: str, agent: Optional[str],
                   now: Optional[datetime]) -> str:
    work = handoff.work_of(folder)
    if work is None:
        return ""
    cmd = _quote_cmd(command)
    author = agent or "<your-agent-slug>"
    leave_cmd = "%s handoff --work %s --author %s --file <path>" % (cmd, work, author)
    close_cmd = "%s handoff --close --work %s --author %s" % (cmd, work, author)
    last = handoff.latest(memory, work)

    if last is None:
        if not compacted:
            return ""
        return (
            "Memboard — conversation just compacted and work '%s' has no handoff yet. If unfinished, leave one while "
            "context is fresh:\n%s\n\nSuggested structure:\n%s" % (work, leave_cmd, handoff.TEMPLATE)
        )

    days = handoff.days_since(str(last.get("when") or ""), now)
    window = _handoff_days(memory)
    if not compacted and window and days is not None and days > window:
        return (
            "Memboard — stale handoff for '%s' (%d days old, by %s). Read it with `%s resume --work %s` "
            "if continuing, or close the work: %s"
            % (work, days, last.get("author") or "unknown", cmd, work, close_cmd)
        )

    txt = str(last.get("text") or "")
    if len(txt) > HANDOFF_CAP:
        last = dict(last, text=txt[:HANDOFF_CAP].rstrip() + "\n… (more: %s resume --work %s)" % (cmd, work))
    parts: List[str] = []
    if compacted:
        parts.append(
            "Memboard — conversation just compacted. Latest handoff for this work is below; update it now if work "
            "progressed before the next compaction."
        )
    else:
        parts.append("Memboard — resuming ongoing work.")
    parts.append(handoff.format_handoff(last, now))
    parts.append("Before wrapping up, save an updated handoff:\n%s\nOr close if complete:\n%s" % (leave_cmd, close_cmd))
    return "\n\n".join(parts)


# --- Agent settings integration ---

def settings_file(home: Path, env: Mapping[str, str]) -> Path:
    return expand_path("${CLAUDE_CONFIG_DIR:~/.claude}", Path(home), dict(env)) / "settings.json"


def _written_path(path: Path, home: Path) -> str:
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return path.as_posix()


def command_line(command: str, memory: Optional[str] = None, agent: str = AGENT,
                 windows: Optional[bool] = None, home: Optional[Path] = None) -> str:
    return _build_hook_cmd(command, " resume --hook --agent %s" % agent, memory, windows, home)


def capture_command_line(command: str, memory: Optional[str] = None, agent: str = AGENT,
                         windows: Optional[bool] = None, home: Optional[Path] = None) -> str:
    return _build_hook_cmd(command, " capture --hook --agent %s" % agent, memory, windows, home)


def _build_hook_cmd(command: str, suffix: str, memory: Optional[str], windows: Optional[bool],
                    home: Optional[Path]) -> str:
    """Build the `sh` command line Claude Code runs for a hook.

    Claude Code runs a hook without a `shell` field through `sh` on every system, Git Bash on Windows, so the line
    is the same POSIX shell code everywhere. On Windows the backslash is only a path separator, so paths are written with
    `/`, which Git Bash and Python read as the same path and which needs no escaping inside double quotes.
    """
    windows = (os.name == "nt") if windows is None else windows
    prog = (command or "").strip()
    if prog.startswith('"') and prog.endswith('"') and len(prog) > 1:
        prog = prog[1:-1]
    if windows:
        prog = prog.replace("\\", "/")
        memory = memory.replace("\\", "/") if memory else memory
    if not prog or any(ch in prog for ch in _UNSAFE_CHARS):
        raise HookError("Cannot build hook command from '%s': pass `--command <path>` without special characters." % prog)
    if memory:
        if any(ch in memory for ch in _UNSAFE_CHARS):
            raise HookError("Memory path contains unsafe shell characters for a hook command.")
        suffix += ' --memory "%s"' % memory
    if "/" not in prog and not prog.startswith("~"):
        return "command -v %s >/dev/null 2>&1 && %s%s; true" % (prog, prog, suffix)
    if prog.startswith("~/"):
        prog = (Path(home) if home is not None else Path.home()).joinpath(prog[2:]).as_posix() if windows \
            else "$HOME/" + prog[2:]
    prog = '"%s"' % prog
    # Git for Windows decides "executable" by extension or a `#!` line, so `-x` would miss a valid launcher there.
    return "test %s %s && %s%s; true" % ("-f" if windows else "-x", prog, prog, suffix)


def _markers_for(event: str) -> Tuple[str, ...]:
    if event in CAPTURE_EVENTS:
        return (CAPTURE_MARKER, LEGACY_CAPTURE_MARKER)
    return (MARKER, LEGACY_MARKER)


def _is_own_hook(entry: Any, markers: Tuple[str, ...]) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("command"), str) and any(
        m in entry["command"] for m in markers
    )


def _without_own_hooks(groups: Any, markers: Tuple[str, ...]) -> Tuple[List[Any], Optional[str]]:
    if groups is None:
        return [], None
    if not isinstance(groups, list):
        raise HookError("Unexpected hooks structure in Claude Code settings; file untouched.")
    found: Optional[str] = None
    kept: List[Any] = []
    for grp in groups:
        if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
            kept.append(grp)
            continue
        others = []
        for item in grp["hooks"]:
            if _is_own_hook(item, markers):
                found = found or item["command"]
            else:
                others.append(item)
        if len(others) == len(grp["hooks"]):
            kept.append(grp)
        elif others:
            cloned = copy.deepcopy(grp)
            cloned["hooks"] = others
            kept.append(cloned)
    return kept, found


def _read_settings(path: Path) -> Optional[dict]:
    from . import extensions
    if not path.exists():
        return None
    raw = extensions._read_raw(path)
    try:
        data = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (UnicodeDecodeError, ValueError):
        data = None
    if not isinstance(data, dict):
        raise HookError("Could not parse Claude Code settings.json; file untouched.")
    return data


def _hooks_obj(data: Optional[dict]) -> Dict[str, Any]:
    hooks = (data or {}).get("hooks")
    if hooks is None:
        return {}
    if not isinstance(hooks, dict):
        raise HookError("Unexpected hooks object in Claude Code settings.json; file untouched.")
    return hooks


def status(home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    home = Path(home) if home is not None else Path.home()
    env = os.environ if env is None else env
    path = settings_file(home, env)
    out: Dict[str, Any] = {
        "agent": AGENT,
        "file": _written_path(path, home),
        "has_agent": path.parent.is_dir(),
        "installed": False,
        "command": None,
        "warning": "",
        "capture": {ev: None for ev in CAPTURE_EVENTS},
        "capture_installed": False,
    }
    try:
        data = _read_settings(path)
        _, found = _without_own_hooks(_hooks_obj(data).get(EVENT), _markers_for(EVENT))
        cap = {
            ev: _without_own_hooks(_hooks_obj(data).get(ev), _markers_for(ev))[1]
            for ev in CAPTURE_EVENTS
        }
    except HookError as err:
        out["warning"] = str(err)
        return out
    out["installed"] = found is not None
    out["command"] = found
    out["capture"] = cap
    out["capture_installed"] = all(cap.values())
    return out


def _hook_group(cmd_str: str) -> dict:
    return {"hooks": [{"type": "command", "command": cmd_str, "timeout": TIMEOUT}]}


def install(line: str, home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None,
            capture_line: Optional[str] = None) -> Tuple[bool, str]:
    from . import extensions
    home = Path(home) if home is not None else Path.home()
    env = os.environ if env is None else env
    path = settings_file(home, env)
    if not path.parent.is_dir():
        return False, "Claude Code config directory not found (%s)." % _written_path(path.parent, home)
    if capture_line is not None:
        return _install_multiple(path, home, {EVENT: line, **{ev: capture_line for ev in CAPTURE_EVENTS}})
    entry = _hook_group(line)
    try:
        data = _read_settings(path)
        if data is None:
            txt = json.dumps({"hooks": {EVENT: [entry]}}, ensure_ascii=False, indent=2) + "\n"
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | extensions.O_BINARY, 0o600)
            try:
                os.write(fd, txt.encode("utf-8"))
            finally:
                os.close(fd)
            return True, "Created %s with the Memboard hook." % _written_path(path, home)
        others, found = _without_own_hooks(_hooks_obj(data).get(EVENT), _markers_for(EVENT))
        if found == line:
            return True, "Already installed in %s." % _written_path(path, home)
        backup = extensions._edit_json(path, ("hooks", EVENT), others + [entry])
    except (HookError, extensions.ToggleError) as err:
        return False, str(err)
    except OSError:
        return False, "Could not write %s; left unchanged." % _written_path(path, home)
    msg = (
        "Installed Memboard hook in %s." % _written_path(path, home) if found is None
        else "Updated existing Memboard hook in %s." % _written_path(path, home)
    )
    if backup is not None:
        msg += " Backup: %s" % _written_path(backup, home)
    return True, msg


def _install_multiple(path: Path, home: Path, event_lines: Dict[str, str]) -> Tuple[bool, str]:
    from . import extensions
    try:
        data = _read_settings(path)
        if data is None:
            txt = json.dumps(
                {"hooks": {ev: [_hook_group(ln)] for ev, ln in event_lines.items()}},
                ensure_ascii=False, indent=2,
            ) + "\n"
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | extensions.O_BINARY, 0o600)
            try:
                os.write(fd, txt.encode("utf-8"))
            finally:
                os.close(fd)
            return True, "Created %s with Memboard hooks." % _written_path(path, home)
        new_hooks = copy.deepcopy(_hooks_obj(data))
        found_map: Dict[str, Optional[str]] = {}
        for ev, ln in event_lines.items():
            others, found_map[ev] = _without_own_hooks(new_hooks.get(ev), _markers_for(ev))
            new_hooks[ev] = others + [_hook_group(ln)]
        if all(found_map[ev] == ln for ev, ln in event_lines.items()):
            return True, "Already installed in %s." % _written_path(path, home)
        backup = extensions._edit_json(path, ("hooks",), new_hooks)
    except (HookError, extensions.ToggleError) as err:
        return False, str(err)
    except OSError:
        return False, "Could not write %s; left unchanged." % _written_path(path, home)
    updated = any(found_map[ev] is not None and found_map[ev] != ln for ev, ln in event_lines.items())
    msg = (
        "Updated existing Memboard hooks in %s." % _written_path(path, home) if updated
        else "Installed Memboard hooks in %s." % _written_path(path, home)
    )
    if backup is not None:
        msg += " Backup: %s" % _written_path(backup, home)
    return True, msg


def uninstall(home: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> Tuple[bool, str]:
    from . import extensions
    home = Path(home) if home is not None else Path.home()
    env = os.environ if env is None else env
    path = settings_file(home, env)
    try:
        data = _read_settings(path)
        new_hooks = copy.deepcopy(_hooks_obj(data))
        removed_any = False
        for ev in (EVENT,) + CAPTURE_EVENTS:
            others, found = _without_own_hooks(new_hooks.get(ev), _markers_for(ev))
            if found is None:
                continue
            removed_any = True
            if others:
                new_hooks[ev] = others
            else:
                new_hooks.pop(ev, None)
        if not removed_any:
            return True, "Memboard hook was not installed in %s." % _written_path(path, home)
        backup = extensions._edit_json(path, ("hooks",), new_hooks if new_hooks else None)
    except (HookError, extensions.ToggleError) as err:
        return False, str(err)
    except OSError:
        return False, "Could not write %s; left unchanged." % _written_path(path, home)
    msg = "Removed Memboard hooks from %s." % _written_path(path, home)
    if backup is not None:
        msg += " Backup: %s" % _written_path(backup, home)
    return True, msg
