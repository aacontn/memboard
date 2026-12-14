"""Multi-agent onboarding: inspect what agents are installed, plug them into a memory, and verify.

Planning is read-only. Writing uses `plug.py`, which backs up every file before inserting the memory block.
"""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from . import TEMPLATE_DIR, layout, paths, plug
from .instructions import AgentLoad, expand_path, scan

CMD_ENV = "MEMBOARD_COMMAND"
LEGACY_CMD_ENV = "MEMBOARD_COMANDO"

UP_TO_DATE = "up-to-date"
FIX = "fix"
OTHER = "other"
MISSING = "missing"
CREATE = "create"

_CMD_RE = re.compile(r"(?:use the command|usa el comando) `([^`]+)`")


@dataclass
class Step:
    """One instruction file and how Memboard would update it."""
    file: Path
    agents: List[str]
    status: str
    display_path: str
    command: Optional[str]
    detail: str = ""

    @property
    def changes(self) -> bool:
        return self.status != UP_TO_DATE


@dataclass
class Plan:
    memory: Path
    create_memory: bool = False
    pages: int = 0
    steps: List[Step] = field(default_factory=list)
    without_personal: List[str] = field(default_factory=list)
    absent: List[str] = field(default_factory=list)
    missing_command: bool = False
    error: str = ""

    @property
    def changes(self) -> int:
        return sum(1 for s in self.steps if s.changes) + (1 if self.create_memory else 0)


@dataclass
class Check:
    agent: str
    ok: bool
    message: str


def _display_path(path: Path, home: Path) -> str:
    try:
        return "~/" + path.relative_to(home).as_posix()
    except ValueError:
        return path.as_posix()


def _from_display(written: str, home: Path) -> Path:
    written = written.strip().strip("\"'")
    if written == "~":
        return home
    return home / written[2:] if written.startswith("~/") else Path(written)


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def command_in_block(file_path: Path) -> Optional[str]:
    """Return the CLI command referenced inside the plug block of `file_path`, or `None`."""
    try:
        parts = plug.split_block(file_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    matched = _CMD_RE.search(parts[1]) if parts else None
    return matched.group(1) if matched else None


def _command_works(written: str, home: Path, env: Dict[str, str]) -> bool:
    head = written.strip()
    head = head[1:head.find('"', 1)] if head.startswith('"') else head.split()[0]
    if "/" in head or "\\" in head or head.startswith("~"):
        return _from_display(head, home).is_file()
    return bool(shutil.which(head, path=env.get("PATH")))


def local_command(home: Path, env: Dict[str, str]) -> Optional[str]:
    """Resolve how Memboard is invoked on this machine (`memboard` on PATH or `$MEMBOARD_COMMAND`)."""
    if shutil.which("memboard", path=env.get("PATH")):
        return "memboard"
    invoked = env.get(CMD_ENV) or env.get(LEGACY_CMD_ENV)
    if invoked and Path(invoked).is_file():
        shown = _display_path(Path(invoked), home)
        return '"%s"' % shown if " " in shown else shown
    return None


def _target_file(load: AgentLoad) -> Optional[Path]:
    for f in load.files:
        if not f.pointer_only and f.real:
            return Path(f.real)
    return Path(load.files[0].real) if load.files and load.files[0].real else None


def _file_to_create(spec: dict, home: Path, env: Dict[str, str]) -> Optional[Path]:
    rules = spec.get("personal") or {}
    rel = rules.get("create") or (rules.get("files") or [None])[0]
    return expand_path(rel, home, env) if rel else None


def plan(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
         display_path: Optional[str] = None, command: Optional[str] = None,
         only: Optional[List[str]] = None, specs: Optional[List[dict]] = None) -> Plan:
    """Inspect agents on this machine and build an onboarding plan without touching disk."""
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    memory = Path(os.path.abspath(str(memory)))
    out = Plan(memory=memory)
    if not paths.is_memory(memory):
        if memory.exists() and (not memory.is_dir() or any(memory.iterdir())):
            out.error = (
                "%s already has files and is not a Memboard folder (missing `MEMORY.md`). "
                "Create a new memory in an empty or nonexistent directory." % memory
            )
            return out
        out.create_memory = True
    else:
        out.pages = len(list(layout.pages_dir(memory).glob("*.md")))

    target_display = display_path or _display_path(memory, home)
    target_cmd = command or local_command(home, env)
    out.missing_command = target_cmd is None

    res = scan(home=home, env=env, specs=specs)
    by_id = {s["id"]: s for s in res.specs}
    steps: Dict[str, Step] = {}
    for agent in res.agents:
        if only and agent.id not in only:
            continue
        if not agent.installed:
            out.absent.append(agent.name)
            continue
        target = _target_file(agent.personal)
        creating = False
        if target is None:
            target = _file_to_create(by_id[agent.id], home, env)
            creating = True
        if target is None:
            out.without_personal.append(agent.name)
            continue
        key = str(target)
        if key in steps:
            steps[key].agents.append(agent.name)
            continue
        step = Step(
            file=target, agents=[agent.name], status=CREATE if creating else MISSING,
            display_path=target_display, command=target_cmd,
        )
        if not creating:
            plugged = plug.plugged_memory(target)
            if plugged and _same_path(_from_display(plugged, home), memory):
                step.display_path = display_path or plugged
                current_cmd = command_in_block(target)
                if current_cmd and not command and (target_cmd is None or _command_works(current_cmd, home, env)):
                    step.command = current_cmd
                if step.display_path == plugged and step.command == current_cmd:
                    step.status = UP_TO_DATE
                else:
                    step.status = FIX
                    step.detail = (
                        "The block does not specify which command to use." if not current_cmd
                        else "The command in the block changed or is missing." if step.command != current_cmd
                        else "The written memory path changed."
                    )
            elif plugged is not None:
                step.status = OTHER
                step.detail = "Currently points to another memory: `%s`." % (plugged or "unknown")
        steps[key] = step
    out.steps = list(steps.values())
    return out


def create_memory(folder: Path) -> None:
    """Create a fresh empty English memory from `memboard/template/`."""
    folder.mkdir(parents=True, exist_ok=True)
    for src in sorted(TEMPLATE_DIR.glob("*.md")):
        shutil.copyfile(str(src), str(folder / src.name))
    (folder / layout.PAGES_DIR).mkdir(exist_ok=True)


def apply_plan(pl: Plan, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
               now: Optional[datetime] = None) -> List[str]:
    """Execute `pl` and return plain-language summaries of every action taken."""
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    done: List[str] = []
    if pl.error:
        return [pl.error]
    if pl.create_memory:
        create_memory(pl.memory)
        done.append("Created memory in `%s`." % _display_path(pl.memory, home))
    for step in pl.steps:
        if not step.changes:
            continue
        res = plug.plug(
            step.file, pl.memory, home, display_path=step.display_path, now=now,
            command=step.command, create=step.status == CREATE,
        )
        line = "`%s`: %s" % (_display_path(step.file, home), res.message)
        if res.backup:
            line += " Backup saved at `%s`." % _display_path(Path(res.backup), home)
        done.append(line)
    pointer = paths.remember(pl.memory, home, env)
    done.append("Saved default memory location in `%s`." % _display_path(pointer, home))
    return done


def verify(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
           only: Optional[List[str]] = None, specs: Optional[List[dict]] = None) -> List[Check]:
    """Verify every installed agent reads a block pointing to `memory` with a working command."""
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    out: List[Check] = []
    if not paths.is_memory(memory):
        return [Check("Memory", False, "Not a memory folder: missing `MEMORY.md` in %s." % memory)]
    for agent in scan(home=home, env=env, specs=specs).agents:
        if not agent.installed or (only and agent.id not in only):
            continue
        found = None
        for f in agent.personal.files:
            plugged = plug.plugged_memory(Path(f.real)) if f.real else None
            if plugged and _same_path(_from_display(plugged, home), memory):
                found = Path(f.real)
                break
        if found is None:
            if not agent.personal.files:
                out.append(Check(agent.name, False, "Does not read any personal instruction file."))
            else:
                out.append(Check(agent.name, False, "Startup instructions do not point to this memory."))
            continue
        cmd = command_in_block(found)
        if not cmd:
            out.append(Check(agent.name, False, "Reads memory, but the block omits the CLI command."))
        elif not _command_works(cmd, home, env):
            out.append(Check(agent.name, False, "Reads memory, but the command in its block was not found: %s." % cmd))
        elif (
            agent.max_bytes and agent.personal.files
            and Path(agent.personal.files[0].real or "") != found
            and agent.personal.bytes > agent.max_bytes
        ):
            out.append(Check(agent.name, False, "Block is present, but the agent truncates earlier files before reaching it."))
        else:
            out.append(Check(agent.name, True, "Reads memory and knows the CLI command."))
    return out


def undo_all(memory: Path, home: Optional[Path] = None) -> List[str]:
    """Remove Memboard blocks from all files recorded in `plugs/` for `memory`."""
    home = home or Path.home()
    done: List[str] = []
    seen = set()
    for entry in plug.plug_log(memory):
        written = str(entry.get("file") or entry.get("archivo") or "")
        if not written or written in seen:
            continue
        seen.add(written)
        target = _from_display(written, home)
        if not target.is_file():
            done.append("`%s`: file no longer exists." % written)
            continue
        done.append("`%s`: %s" % (written, plug.unplug(target, memory, home).message))
    return done or ["No plugged instruction files are recorded for this memory."]


def shortening_hints(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None,
                     only: Optional[List[str]] = None, specs: Optional[List[dict]] = None,
                     command: str = "memboard") -> List[str]:
    """Return brief hints when plugged personal files exceed size limits or duplicate memory sections."""
    from . import shorten
    home = home or Path.home()
    env = dict(os.environ) if env is None else env
    if not paths.is_memory(memory):
        return []
    res = scan(home=home, env=env, specs=specs)
    by_id = {s["id"]: s for s in res.specs}
    files: List[Path] = []
    readers: Dict[str, List[shorten.Reader]] = {}
    for agent in res.agents:
        if not agent.installed or (only and agent.id not in only):
            continue
        personal = _target_file(agent.personal)
        if personal is None:
            continue
        plugged = plug.plugged_memory(personal)
        if not plugged or not _same_path(_from_display(plugged, home), memory):
            continue
        key = str(personal.resolve())
        if key not in readers:
            files.append(personal)
            readers[key] = []
        readers[key].append(shorten.Reader(
            agent.name, True, agent.personal.bytes, agent.max_bytes, agent.max_file_bytes,
            by_id.get(agent.id, {}).get("recommended_lines"),
        ))
    hints: List[str] = []
    for fpath in files:
        try:
            raw = fpath.read_bytes()
        except OSError:
            continue
        txt = raw.decode("utf-8", errors="replace")
        line_count = txt.count("\n") + (0 if txt.endswith("\n") or not txt else 1)
        sec_count, dup_bytes = shorten.already_in_memory(fpath, memory, home)
        if not shorten.worth_warning(dup_bytes):
            sec_count = 0
        over = [r.name for r in readers[str(fpath.resolve())] if shorten.limits_exceeded(r, len(raw), line_count)]
        if not sec_count and not over:
            continue
        msg = "`%s` is %s" % (shorten._display_path(fpath, home), shorten._kb(len(raw)))
        if sec_count:
            msg += " and %s of it is already in memory (%d section%s)" % (
                shorten._kb(dup_bytes), sec_count, "" if sec_count == 1 else "s")
        if over:
            msg += "%sdoes not fit in full for %s" % ("; " if sec_count else ": ", _join_names(over))
        hints += [msg + ".", "`%s shorten` shows what can be safely moved out." % command]
    return hints


def _join_names(names: List[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def format_plan(pl: Plan, home: Path) -> str:
    if pl.error:
        return pl.error
    lines: List[str] = []
    if pl.create_memory:
        lines.append("Memory: would create a new folder at `%s`." % _display_path(pl.memory, home))
    else:
        lines.append("Memory: `%s` (%d pages)." % (_display_path(pl.memory, home), pl.pages))
    if pl.missing_command:
        lines.append(
            "Could not find `memboard` on PATH. Pass `--command`, e.g. `--command \"python -m memboard\"`, "
            "so agents know how to invoke it."
        )
    lines.append("")
    if not pl.steps:
        lines.append("No installed agent reading a personal instruction file was found.")
    for step in pl.steps:
        where = "`%s`" % _display_path(step.file, home)
        if step.status == CREATE:
            lines.append("%s does not have a personal instruction file yet." % _join_names(step.agents))
            lines.append("  Would create %s with the Memboard block." % where)
        else:
            lines.append("%s read %s." % (_join_names(step.agents), where))
            if step.status == UP_TO_DATE:
                lines.append("  Already plugged into this memory. Untouched.")
            elif step.status == FIX:
                lines.append("  Already plugged into this memory. %s Would update only the block." % step.detail)
            elif step.status == OTHER:
                lines.append("  %s Would update the block to point here." % step.detail)
            else:
                lines.append("  Would prepend the Memboard block without altering existing rules, keeping a backup.")
        lines.append("")
    if pl.without_personal:
        lines += [
            "%s do not read a global personal file (configured per project instead)." % _join_names(pl.without_personal),
            "",
        ]
    if pl.absent:
        lines += ["Not installed: %s." % ", ".join(pl.absent), ""]
    sample = next((s for s in pl.steps if s.changes), None)
    if sample:
        lines += ["Block to insert:", ""]
        lines += ["  " + ln for ln in plug.block(sample.display_path, sample.command).strip().splitlines()]
        lines.append("")
    return "\n".join(lines).rstrip("\n")
