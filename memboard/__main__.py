"""Command-line entry point (`python3 -m memboard <command>`).

Handles inspection and instruction-file commands (`instructions`, `sources`, `health`, `plug`,
`unplug`) and delegates memory-scoped commands to `commands.py` and `extra_commands.py`.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path
from typing import List

from . import layout
from .improvements import Improvement, _kb, propose
from .instructions import InstructionFile, ScanResult, scan


def _configure_stdio() -> None:
    """Force UTF-8 output on platforms (e.g. Windows) where consoles default to legacy codepages."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _short(path: str, home: Path) -> str:
    """Format `path` using `~/` when inside `home`."""
    try:
        return "~/" + Path(path).relative_to(home).as_posix()
    except ValueError:
        return path


def _how_loaded(f: InstructionFile, home: Path) -> str:
    p = "`%s`" % _short(f.path, home)
    if f.symlink_to:
        return "%s (symlink -> `%s`)" % (p, _short(f.real or f.symlink_to, home))
    if f.pointer_only:
        return "%s (only imports %s)" % (p, " and ".join("`%s`" % _short(i, home) for i in f.imports))
    return "%s (%s, %d lines)" % (p, _kb(f.bytes), f.lines)


def _trim(items: List[str], cap: int) -> List[str]:
    if len(items) <= cap:
        return items
    return items[:cap] + ["... and %d more" % (len(items) - cap)]


def format_instructions(state: ScanResult, improvements_list: List[Improvement], home: Path, show_all: bool = False) -> str:
    out: List[str] = ["What each coding agent loads at session start", ""]
    present = [a for a in state.agents if a.installed]
    finals: dict[str, List[str]] = {}
    contents: dict[str, InstructionFile] = {}
    for agent in present:
        out.append(agent.name)
        if not any(Path(p).name == p for p in agent.detected_by):
            out.append("  Config folder `%s` is present; binary not found on PATH."
                       % _short(agent.detected_by[0], home))
        if not agent.personal.files:
            out.append("  No personal instruction file found.")
        for f in agent.personal.files:
            if any(f.real in other.imports for other in agent.personal.files):
                continue
            out.append("  Reads " + _how_loaded(f, home))
        for f in agent.personal.files:
            if not f.pointer_only and f.real:
                finals.setdefault(f.real, []).append(agent.name)
                contents[f.real] = f
        out.append("")

    absent = [a.name for a in state.agents if not a.installed]
    if absent:
        out += ["Not installed: " + ", ".join(absent) + ".", ""]

    from .plug import plugged_memory
    for real, who in finals.items():
        f = contents[real]
        if len(who) > 1:
            out.append("%s share the same file: `%s`." % (" and ".join([", ".join(who[:-1]), who[-1]]), _short(real, home)))
        plugged = plugged_memory(Path(real))
        out.append("Memory: %s." % ("plugged at `%s`" % plugged if plugged else "not plugged yet"))
        out.append("Contents of `%s` (%s, %d lines):" % (_short(real, home), _kb(f.bytes), f.lines))
        for sec in f.sections:
            if sec.level == 2 or (sec.level == 1 and len(f.sections) == 1):
                out.append("  %-52s %8s" % (sec.title[:52], _kb(sec.bytes)))
        out.append("")

    if state.projects:
        shapes: dict[str, List[str]] = {}
        for project in state.projects:
            parts = []
            for name, f in sorted(project.files.items()):
                if f.pointer_only:
                    parts.append("`%s` pointer" % name)
                elif f.symlink_to:
                    parts.append("`%s` symlink" % name)
                elif f.exists:
                    parts.append("`%s` text" % name)
            shapes.setdefault(" + ".join(parts) or "no instructions", []).append(project.name)
        out.append("Projects: %d" % len(state.projects))
        for shape, names in sorted(shapes.items(), key=lambda pair: -len(pair[1])):
            out.append("  %3d  %s" % (len(names), shape))
            if len(names) <= 3:
                out.append("       " + ", ".join(names))
        out.append("")

    out.append("Suggested improvements" if improvements_list else "No improvements needed.")
    for idx, imp in enumerate(improvements_list, 1):
        out += ["", "%d. %s" % (idx, imp.issue), "   Suggestion: " + imp.suggestion]
        for line in _trim(imp.where, len(imp.where) if show_all else 8):
            out.append("   - " + line)
    out += ["", "Read-only check: no files were modified."]
    return "\n".join(out)


def _block(title: str, items: List[str]) -> List[str]:
    return ["", "%s: %d" % (title, len(items))] + ["  - " + item for item in items] if items else []


def _cmd_plug(args: argparse.Namespace) -> int:
    from . import plug
    home = Path(args.home).expanduser() if args.home else Path.home()
    target_file = Path(args.file).expanduser()
    memory = Path(args.memory).expanduser()
    if args.command_name == "plug":
        res = plug.plug(target_file, memory, home, args.alias_path, command=args.command)
    elif args.restore:
        res = plug.restore(target_file, memory, home)
    else:
        res = plug.unplug(target_file, memory, home)
    print(res.message)
    if res.backup:
        print("Backup: " + res.backup)
    return 0 if res.changed or "Already plugged" in res.message else 1


def _cmd_sources(args: argparse.Namespace) -> int:
    from . import sources
    memory = Path(args.memory).expanduser()
    home = Path(args.home).expanduser() if args.home else Path.home()
    src_file = layout.sources_path(memory)
    if not src_file.is_file():
        print("This memory has no source registry (`%s`)." % src_file.name)
        return 2
    if args.stamp:
        print("Digests stamped: %d" % sources.stamp(memory, home))
    res = sources.check(memory, home)
    out = ["Up to date: %d" % res.up_to_date]
    out += _block("Unread files present in tracked locations", res.unread)
    out += _block("Changed on disk since last read", res.changed)
    out += _block("Pointing to missing pages", res.missing_page)
    out += _block("Missing target page or `skip:` reason", res.no_target)
    out += _block("Unstamped entries (run --stamp to record digests)", res.unstamped)
    out += _block("Currently unavailable locations or files", res.unavailable)
    print("\n".join(out))
    return 0 if res.ok else 1


def _cmd_health(args: argparse.Namespace) -> int:
    from . import health
    memory = Path(args.memory).expanduser()
    res = health.check(memory)
    out = ["Pages: %d (%s)" % (res.pages, _kb(res.bytes))]
    out += _block("Broken wiki-links", res.broken_links)
    out += _block("Unindexed pages", res.unindexed)
    out += _block("Index entries pointing to missing pages", res.missing_pages)
    out += _block("Incomplete frontmatter headers", res.headers)
    out += _block("Secret-like strings", res.secrets)
    if res.missing_log:
        out += ["", "Missing log file (`log.md`)."]
    if res.ok:
        out += ["", "All checks passed."]
    out += _block("Warnings (non-fatal)", res.warnings)
    print("\n".join(out))
    return 0 if res.ok else 1


def main(argv: List[str]) -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(prog="memboard", description="Plain-text shared memory for coding agents.")
    subparsers = parser.add_subparsers(dest="command_name")

    inst = subparsers.add_parser(
        "instructions",
        help="Show which instruction files each agent reads and suggest improvements (read-only).",
    )
    inst.add_argument("--projects", action="append", default=[], metavar="DIR",
                      help="Project directory or parent folder containing projects (repeatable).")
    inst.add_argument("--home", metavar="DIR", help="Override home directory for inspection.")
    inst.add_argument("--json", action="store_true", help="Output JSON.")
    inst.add_argument("--all", action="store_true", help="Do not truncate long lists.")

    src = subparsers.add_parser(
        "sources",
        help="Check `sources.md` for unread or modified source files.",
    )
    src.add_argument("memory", metavar="DIR")
    src.add_argument("--stamp", action="store_true", help="Compute and record SHA-256 digests for unstamped entries.")
    src.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)

    hlth = subparsers.add_parser(
        "health",
        help="Run structural health checks on a memory folder (read-only).",
    )
    hlth.add_argument("memory", metavar="DIR")

    for name, help_text in (
        ("plug", "Insert the Memboard pointer block at the top of an instruction file (creates a backup first)."),
        ("unplug", "Remove the Memboard pointer block from an instruction file."),
    ):
        p = subparsers.add_parser(name, help=help_text)
        p.add_argument("file", metavar="FILE", help="Instruction file (e.g. ~/.claude/CLAUDE.md or ~/AGENTS.md).")
        p.add_argument("--memory", required=True, metavar="DIR")
        p.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)
        if name == "plug":
            p.add_argument("--as", dest="alias_path", metavar="PATH", help="Display path written into the block.")
            p.add_argument("--command", metavar="CMD", help="Command name/path agents should run.")
        else:
            p.add_argument("--restore", action="store_true", help="Restore the exact pre-plug backup file.")

    from . import commands
    commands.register(subparsers)
    args = parser.parse_args(argv)
    handled = commands.run(args)
    if handled is not None:
        return handled
    if args.command_name in ("plug", "unplug"):
        return _cmd_plug(args)
    if args.command_name == "sources":
        return _cmd_sources(args)
    if args.command_name == "health":
        return _cmd_health(args)
    if args.command_name != "instructions":
        parser.print_help()
        return 2

    home = Path(args.home).expanduser() if args.home else Path.home()
    state = scan(home=home, folders=[Path(p).expanduser() for p in args.projects])
    imps = propose(state, home)
    if args.json:
        payload = {"state": dataclasses.asdict(state), "improvements": [dataclasses.asdict(m) for m in imps]}
        payload["state"].pop("specs", None)
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    else:
        print(format_instructions(state, imps, home, args.all))
    return 0


def entry() -> None:
    """Console script entry point (`memboard ...`)."""
    sys.exit(main(sys.argv[1:]))


if __name__ == "__main__":
    entry()
