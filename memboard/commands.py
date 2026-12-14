"""Memory-scoped CLI commands: note, search, history, undo, graph, view, start, propose, proposals,
accept, reject, review, export, settings, collect, profile, import-origin, open, connector, install,
hook, version, init, use, and extensions.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import List, Optional

from . import config, layout, paths


def _command_name() -> str:
    return os.environ.get("MEMBOARD_COMMAND") or os.environ.get("MEMBOARD_COMANDO") or "memboard"


def _workshop_dir() -> Path:
    val = os.environ.get("MEMBOARD_WORKSHOP") or os.environ.get("MEMBOARD_TALLER")
    return Path(val) if val else Path(tempfile.gettempdir()) / "memboard"


def _memory_of(args: argparse.Namespace) -> Optional[Path]:
    memory = paths.locate(getattr(args, "memory", None))
    if memory is None or not paths.is_memory(memory):
        print(
            "Memory not found%s. Pass `--memory <folder>` or set `MEMBOARD_MEMORY`."
            % (" at %s" % memory if memory else ""),
            file=sys.stderr,
        )
        return None
    return memory


def _read_input_text(from_path: Optional[str]) -> Optional[str]:
    if from_path:
        return Path(from_path).expanduser().read_text(encoding="utf-8")
    if sys.stdin is None or sys.stdin.isatty():
        return None
    raw = sys.stdin.buffer.read().decode("utf-8")
    return raw if raw.strip() else None


def _parse_iso_date(text: str) -> Optional[date]:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        print("Invalid date '%s': expected YYYY-MM-DD (for example 2026-03-01)." % text)
        return None


def _print_result(result) -> int:
    print(result.message)
    if getattr(result, "id", None):
        print("ID: " + result.id)
    if getattr(result, "proposal", None):
        print("Proposal: " + result.proposal)
    for warning in getattr(result, "warnings", None) or []:
        print("Warning: " + warning)
    return 0 if result.ok else 1


def _extract_json_list(text: Optional[str]):
    from . import review
    return review.extract_json(text or "")


def _print_received(received, cmd: str) -> int:
    for prop in received.saved:
        print("Saved proposal %s: %s" % (prop.id, prop.title))
    for msg in received.discarded:
        print(msg)
    if not received.saved and not received.discarded:
        print("No proposals found in input.")
    if received.saved:
        print("Waiting for owner decision. View them with: %s proposals" % cmd)
    return 0 if received.saved or not received.discarded else 1


def _author_or_owner(args: argparse.Namespace, memory: Path, owner: str) -> Optional[str]:
    from . import gate
    author = getattr(args, "author", None)
    if gate.is_interactive_human():
        return author or owner
    if not author:
        print("Missing `--author <agent-slug>`: agents cannot omit their author slug or sign as owner.")
        return None
    err = gate.check_author(memory, author)
    if err:
        print(err)
        return None
    return author


def _guard_author_slug(author: str) -> Optional[str]:
    from . import guard
    return guard.check_author_slug(author)


def register(subparsers) -> None:
    def with_memory(parser):
        parser.add_argument(
            "--memory",
            metavar="DIR",
            help="Memory folder. Defaults to MEMBOARD_MEMORY, saved `use` path, or ancestor directory.",
        )
        return parser

    note = with_memory(subparsers.add_parser(
        "note",
        help="Create or update a page with timestamp, author, secret redaction, index update, log, and undo history.",
    ))
    note.add_argument("page", metavar="SLUG", help="Lowercase ASCII slug with hyphens, e.g. how-we-work.")
    note.add_argument("--author", "--by", dest="author", required=True, help="Author slug, e.g. claude-code.")
    note.add_argument("--file", "--from", dest="input_file", metavar="FILE",
                      help="Read page text from FILE instead of stdin.")
    note.add_argument("--append", action="store_true", help="Append to the existing body instead of replacing it.")
    note.add_argument("--summary", help="One-line summary (required for a new page).")
    note.add_argument("--location", action="append", metavar="LOC", help="External location (repeatable).")
    note.add_argument("--no-locations", action="store_true", help="Remove existing locations.")
    note.add_argument("--section", help="Target section in index.md.")
    note.add_argument("--superseded-by", metavar="SLUG", help="Slug of the replacement page.")
    note.add_argument("--replace", metavar="SNIPPET",
                      help="Outdated line snippet to move under `## Before` (cannot combine with body text).")
    note.add_argument("--with", dest="with_line", metavar="LINE",
                      help="With `--replace`: the complete replacement line.")
    note.add_argument("--until", metavar="YYYY-MM-DD",
                      help="With `--replace`: end date for the retired fact (defaults to today).")
    note.add_argument("--alias", action="append", metavar="NAME", help="Alternative name/abbreviation (repeatable).")
    note.add_argument("--no-aliases", action="store_true", help="Remove existing aliases.")
    note.add_argument("--why", default="", help="One-sentence reason recorded in log and history.")
    note.add_argument("--requested", action="store_true", help="Mark that the human owner explicitly requested this.")

    search_p = with_memory(subparsers.add_parser("search", help="Search pages by keyword (read-only)."))
    search_p.add_argument("words", nargs="+", metavar="WORD")
    search_p.add_argument("-n", type=int, default=10, metavar="LIMIT")
    search_p.add_argument("--as-of", metavar="YYYY-MM-DD", help="Search pages as they stood at the end of this date.")

    hist = with_memory(subparsers.add_parser("history", help="List recent edits and their undo IDs."))
    hist.add_argument("-n", type=int, default=20, metavar="LIMIT")

    undo_p = with_memory(subparsers.add_parser("undo", help="Revert the latest edit or a specific entry ID."))
    undo_p.add_argument("id", nargs="?", metavar="ID")
    undo_p.add_argument("--author", "--by", dest="author", required=True)

    graph_p = with_memory(subparsers.add_parser("graph", help="Show wiki-link graph statistics (read-only)."))
    graph_p.add_argument("--json", action="store_true")

    view_p = with_memory(subparsers.add_parser(
        "view",
        help="Generate a standalone offline HTML snapshot (never launches a browser).",
    ))
    view_p.add_argument("--output", metavar="FILE", help="Output HTML path.")

    start_p = with_memory(subparsers.add_parser(
        "start",
        help="Connect installed coding agents to this memory (`--apply` writes, default previews).",
    ))
    start_p.add_argument("--apply", action="store_true", help="Apply changes (dry-run without this).")
    start_p.add_argument("--undo", action="store_true", help="Remove Memboard plug blocks from agents.")
    start_p.add_argument("--only", action="append", metavar="AGENT", help="Limit to specific agent ID (repeatable).")
    start_p.add_argument("--as", dest="alias_path", metavar="PATH", help="Display path written into plug blocks.")
    start_p.add_argument("--command", metavar="CMD", help="Command name agents should invoke.")
    start_p.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)

    prop = with_memory(subparsers.add_parser(
        "propose",
        help="Stage proposed changes from JSON without touching pages directly.",
    ))
    prop.add_argument("--from", dest="from_arg", metavar="AUTHOR_OR_FILE",
                      help="Author slug (or JSON file path when `--author`/`--by` is given).")
    prop.add_argument("--author", "--by", dest="author_opt", metavar="AUTHOR",
                      help="Author slug when using `--file` (or `--from FILE`).")
    prop.add_argument("--file", "--input", dest="input_file", metavar="FILE",
                      help="JSON proposals file (defaults to stdin).")

    props_p = with_memory(subparsers.add_parser("proposals", help="List pending proposals or inspect one in full."))
    props_p.add_argument("id", nargs="?", metavar="ID")
    props_p.add_argument("--all", action="store_true", help="Include accepted, rejected, and expired proposals.")

    acc = with_memory(subparsers.add_parser("accept", help="Accept a pending proposal and apply its changes."))
    acc.add_argument("id", metavar="ID")
    acc.add_argument("--option", type=int, metavar="N", help="1-based option index for multi-choice proposals.")
    acc.add_argument("--author", "--by", dest="author", help="Author slug (defaults to configured owner).")

    rej = with_memory(subparsers.add_parser("reject", help="Reject a pending proposal."))
    rej.add_argument("id", metavar="ID")
    rej.add_argument("--author", "--by", dest="author", help="Author slug (defaults to configured owner).")
    rej.add_argument("--note", default="", help="Optional rejection note.")

    rev = with_memory(subparsers.add_parser(
        "review",
        help="Review memory for duplicates, contradictions, and stale facts, producing proposals only.",
    ))
    rev.add_argument("--prompt", action="store_true", help="Print the agent review prompt (no model invoked).")
    rev.add_argument("--full", action="store_true", help="With --prompt: include full page contents.")
    rev.add_argument("--response", metavar="FILE", help="Ingest JSON proposals from FILE (or `-` for stdin).")
    rev.add_argument("--author", "--by", dest="author", help="Author slug for --response.")
    rev.add_argument("--run", action="store_true", help="Invoke configured `review.command`.")

    exp = with_memory(subparsers.add_parser("export", help="Export memory into an agent-native folder format."))
    exp.add_argument("--for", dest="agent", metavar="AGENT", help="Target agent (`claude-code`, `codex`, `gemini-cli`).")
    exp.add_argument("--format", metavar="FMT", help="Format: `instructions`, `single-file`, `claude-memory`.")
    exp.add_argument("--output", metavar="DIR", help="Destination folder.")

    cfg = with_memory(subparsers.add_parser("settings", help="Inspect or modify settings (`memboard settings KEY VAL`)."))
    cfg.add_argument("key", nargs="?", metavar="KEY")
    cfg.add_argument("value", nargs="?", metavar="VALUE")
    cfg.add_argument("--reset", action="store_true", help="Reset KEY to its default value.")

    col = with_memory(subparsers.add_parser(
        "collect",
        help="Record manual edits to pages with redaction, index refresh, log, and undo history.",
    ))
    col.add_argument("--author", "--by", dest="author", help="Author slug (defaults to owner).")
    col.add_argument("--dry-run", "--check", dest="dry_run", action="store_true",
                     help="Show uncollected manual edits without modifying disk.")

    prof = with_memory(subparsers.add_parser("profile", help="Show owner profile status or agent prompt."))
    prof.add_argument("--prompt", action="store_true", help="Print agent prompt to propose an owner profile.")

    imp = with_memory(subparsers.add_parser(
        "import-origin",
        help="Import memories exported from ChatGPT, Claude, or Gemini into `origins/` as unread sources.",
    ))
    imp.add_argument("origin", nargs="?", metavar="ORIGIN")
    imp.add_argument("--file", "--from", dest="input_file", metavar="FILE", help="Input file (defaults to stdin).")
    imp.add_argument("--author", "--by", dest="author", help="Author slug (defaults to owner).")

    open_p = with_memory(subparsers.add_parser(
        "open",
        help="Start the local loopback web UI server and print its URL (never launches a browser).",
    ))
    open_p.add_argument("--port", type=int, metavar="PORT")
    open_p.add_argument("--minutes", type=int, metavar="MIN")

    conn = with_memory(subparsers.add_parser(
        "connector",
        help="Run the stdio MCP connector for desktop apps (or print config JSON with `--show`).",
    ))
    conn.add_argument("--author", "--by", dest="author", metavar="AGENT", help="Agent author slug (e.g. claude-app).")
    conn.add_argument("--show", action="store_true", help="Print MCP config JSON without starting the server.")

    inst = with_memory(subparsers.add_parser(
        "install",
        help="Install Memboard launcher and default memory location (`--apply` executes, default previews).",
    ))
    inst.add_argument("--into", metavar="DIR", help="Destination folder for your memory.")
    inst.add_argument("--from", dest="from_replica", metavar="DIR", help="Pull memory from an existing shared replica.")
    inst.add_argument("--apply", action="store_true", help="Apply installation plan.")
    inst.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)

    hk = with_memory(subparsers.add_parser(
        "hook",
        help="Configure Claude Code SessionStart/SessionEnd hooks (`--apply` writes, default previews).",
    ))
    hk.add_argument("--apply", action="store_true", help="Install the hook.")
    hk.add_argument("--remove", action="store_true", help="Remove only Memboard hooks.")
    hk.add_argument("--command", metavar="CMD", help="Memboard command path to embed in the hook.")
    hk.add_argument("--capture", action="store_true", help="Also install session-end capture hooks.")
    hk.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)

    subparsers.add_parser("version", help="Print Memboard version and format version.")

    init_p = subparsers.add_parser("init", aliases=["new"], help="Create an empty memory folder.")
    init_p.add_argument("folder", metavar="DIR")

    use_p = subparsers.add_parser("use", help="Remember the default memory folder for future commands.")
    use_p.add_argument("folder", metavar="DIR")

    ext_p = subparsers.add_parser(
        "extensions",
        help="List MCP servers, plugins, and skills across installed agents, or disable/enable one.",
    )
    ext_p.add_argument("action", nargs="?", choices=("disable", "enable"), metavar="disable|enable")
    ext_p.add_argument("id", nargs="?", metavar="ID")
    ext_p.add_argument("--json", action="store_true")
    ext_p.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)

    from . import extra_commands
    extra_commands.register(subparsers, with_memory)


def _init_memory(folder: Path) -> int:
    from . import TEMPLATE_DIR
    if folder.exists() and any(folder.iterdir()):
        print("%s is not empty: a new memory requires an empty or non-existent folder." % folder)
        return 1
    from . import start
    start.create_memory(folder)
    if TEMPLATE_DIR.is_dir():
        for f in sorted(TEMPLATE_DIR.glob("*.md")):
            if not (folder / f.name).exists():
                (folder / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    print("Created memory at %s. Run `memboard instructions` or `memboard start` to connect agents." % folder)
    return 0


def _extensions(args: argparse.Namespace) -> int:
    from . import extensions
    home = Path(args.home).expanduser() if args.home else Path.home()
    if args.action:
        if not args.id:
            print("Missing extension ID. Run `memboard extensions` to list IDs.")
            return 2
        ok, msg = extensions.toggle(args.id, args.action == "enable", home=home)
        print(msg)
        return 0 if ok else 1
    if args.json:
        json.dump(extensions.to_data(home), sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
        return 0
    print(extensions.format_plain(extensions.scan(home), home))
    return 0


def _install(args: argparse.Namespace) -> int:
    from . import hook, install, start
    home = Path(args.home).expanduser() if args.home else Path.home()
    env = dict(os.environ)
    current = paths.locate(args.memory, home, env)
    if current is not None and not paths.is_memory(current):
        current = None
    pl = install.plan(home, env, current, args.into, args.from_replica)
    if pl.error or not args.apply or not pl.changes:
        print(install.format_plan(pl, home))
    if pl.error:
        return 1
    if not args.apply:
        if pl.changes:
            flags = "".join(
                ' %s "%s"' % (flag, val)
                for flag, val in (("--into", args.into), ("--from", args.from_replica))
                if val
            )
            print("\nNo changes made. To apply: %s install%s --apply"
                  % (start.local_command(home, env) or "memboard", flags))
        return 0
    if not pl.changes:
        return 0
    print("\n".join(install.apply_plan(pl, home, env)))
    if not paths.is_memory(pl.memory) or not pl.launcher.is_file():
        return 1
    print("\nTo plug your agents into this memory:\n  \"%s\" start --apply" % pl.launcher)
    try:
        if hook.status(home, env).get("installed"):
            print("And to keep Claude Code session hooks updated:\n  \"%s\" hook --apply" % pl.launcher)
    except Exception:
        pass
    return 0


def _start(args: argparse.Namespace) -> int:
    from . import start
    home = Path(args.home).expanduser() if args.home else Path.home()
    env = dict(os.environ)
    memory = paths.locate(args.memory, home, env)
    if memory is None:
        print("Cannot locate memory folder. Pass `--memory <folder>` (an empty/new path creates one).")
        return 2
    if args.undo:
        print("\n".join(start.undo_all(memory, home)))
        return 0
    pl = start.plan(memory, home, env, args.alias_path, args.command, args.only)
    print(start.format_plan(pl, home))
    if pl.error:
        return 1
    cmd = start.local_command(home, env) or "memboard"
    if not args.apply:
        print()
        if pl.changes:
            print("No changes made. To apply: %s start --apply%s"
                  % (cmd, " --memory " + args.memory if args.memory else ""))
            print("To revert later: %s start --undo" % cmd)
            _shortening_hints(pl.memory, home, env, args.only, cmd)
            return 0
    else:
        print("\nDone:")
        print("\n".join("  " + line for line in start.apply_plan(pl, home, env)))
        print()
    checks = start.verify(pl.memory, home, env, args.only)
    print("Verification:")
    print("\n".join("  %s: %s" % (c.agent, c.message[:1].lower() + c.message[1:]) for c in checks)
          or "  No installed agents to verify.")
    _shortening_hints(pl.memory, home, env, args.only, cmd)
    return 0 if checks and all(c.ok for c in checks) else 1


def _shortening_hints(memory: Path, home: Path, env: dict, only: Optional[List[str]], cmd: str) -> None:
    from . import start
    try:
        lines = start.shortening_hints(memory, home, env, only, command=cmd)
    except Exception:
        return
    if lines:
        print("\n" + "\n".join(lines))


def run(args: argparse.Namespace) -> Optional[int]:
    from . import extra_commands
    cmd_name = args.command_name
    if cmd_name in ("init", "new"):
        return _init_memory(Path(args.folder).expanduser())
    if cmd_name == "use":
        folder = Path(os.path.abspath(str(Path(args.folder).expanduser())))
        if not paths.is_memory(folder):
            print("No memory found at %s (missing `MEMORY.md` / `MEMORIA.md`)." % folder)
            return 1
        ptr = paths.remember(folder)
        print("Saved in %s: active memory is %s." % (ptr, folder))
        return 0
    if cmd_name == "start":
        return _start(args)
    if cmd_name == "install":
        return _install(args)
    if cmd_name == "extensions":
        return _extensions(args)
    if cmd_name == "hook":
        return extra_commands.cmd_hook(args)
    if cmd_name == "resume" and getattr(args, "hook", False):
        return extra_commands.resume_in_hook(args)
    if cmd_name == "capture" and getattr(args, "hook", False):
        return extra_commands.capture_in_hook(args)
    if cmd_name == "version":
        from . import FORMAT_VERSION, __version__
        print("Memboard %s · memory format %d" % (__version__, FORMAT_VERSION))
        return 0

    memory_cmds = (
        "note", "search", "history", "undo", "graph", "view", "propose", "proposals",
        "accept", "reject", "review", "export", "settings", "collect", "open",
        "profile", "import-origin", "connector",
    ) + extra_commands.COMMANDS
    if cmd_name not in memory_cmds:
        return None
    memory = _memory_of(args)
    if memory is None:
        return 2
    if cmd_name in extra_commands.COMMANDS:
        return extra_commands.run(cmd_name, args, memory)

    cmd = _command_name()

    if cmd_name == "note":
        from . import gate, guard
        if args.with_line is not None and args.replace is None:
            print("`--with` requires `--replace` to specify the line being replaced.")
            return 2
        if args.replace is not None and (args.append or args.input_file):
            print("`--replace` cannot be combined with `--append` or `--file`.")
            return 2
        text = None if args.replace is not None else _read_input_text(args.input_file)
        locs: Optional[List[str]] = [] if args.no_locations else args.location
        aliases: Optional[List[str]] = [] if args.no_aliases else args.alias
        note_fn = guard.note if gate.is_interactive_human() else gate.note
        return _print_result(note_fn(
            memory,
            args.page,
            args.author,
            None if args.append else text,
            append=text if args.append else None,
            summary=args.summary,
            locations=locs,
            section=args.section,
            superseded_by=args.superseded_by,
            why=args.why,
            requested=args.requested,
            replace=args.replace,
            with_line=args.with_line,
            until=args.until,
            aliases=aliases,
        ))

    if cmd_name == "search":
        from . import search
        query = " ".join(args.words)
        if args.as_of:
            from . import when
            target_date = _parse_iso_date(args.as_of)
            if target_date is None:
                return 2
            hits = when.search_as_of(memory, query, target_date, args.n)
            print(when.format_search_as_of(query, target_date, hits))
            return 0 if hits else 1
        hits = search.search(memory, query, args.n)
        if not hits:
            print("No matching pages found.")
            return 1
        pdir_name = layout.pages_dir(memory).name
        for h in hits:
            print("%s — %s\n  %s\n  %s/%s.md" % (h.title, h.summary, h.snippet, pdir_name, h.page))
        return 0

    if cmd_name == "history":
        from . import guard
        entries = guard.history(memory, args.n, include_snapshots=False)
        if not entries:
            print("No recorded edits yet.")
        for e in entries:
            print("%s  %s  %s  %s  %s — %s" % (
                e.get("id"), e.get("when"), e.get("author"), e.get("action"),
                e.get("page"), e.get("why") or "",
            ))
        return 0

    if cmd_name == "undo":
        from . import gate, guard
        undo_fn = guard.undo if gate.is_interactive_human() else gate.undo
        return _print_result(undo_fn(memory, args.id, args.author))

    if cmd_name == "graph":
        from . import graph
        g = graph.build(memory)
        if args.json:
            import dataclasses
            json.dump(
                {"nodes": {n: dataclasses.asdict(node) for n, node in g.nodes.items()}, "broken": g.broken},
                sys.stdout,
                ensure_ascii=False,
                indent=1,
            )
            sys.stdout.write("\n")
            return 0
        edges = sum(len(n.outgoing) for n in g.nodes.values())
        islands = g.islands()
        out = ["Pages: %d · links: %d · connected components: %d" % (len(g.nodes), edges, len(islands))]
        most = g.most_linked(8)
        if most:
            out += ["", "Most linked:"] + ["  %3d  %s" % (count, name) for name, count in most]
        for label, names in (("Unreferenced pages", g.unreferenced()), ("Orphan pages (no links)", g.orphans())):
            if names:
                out += ["", "%s: %d" % (label, len(names))] + ["  - " + n for n in names]
        if g.broken:
            out += ["", "Broken wiki-links: %d" % len(g.broken)] + ["  - %s -> [[%s]]" % pair for pair in g.broken]
        if len(islands) > 1:
            out += ["", "Disconnected components:"] + ["  - " + ", ".join(isle) for isle in islands[1:]]
        print("\n".join(out))
        return 0

    if cmd_name == "view":
        from . import view
        if args.output:
            output = Path(args.output).expanduser()
        else:
            output = _workshop_dir() / (memory.resolve().name + ".html")
        output.parent.mkdir(parents=True, exist_ok=True)
        html_doc = view.generate(memory)
        output.write_text(html_doc, encoding="utf-8")
        if os.name != "nt":
            try:
                os.chmod(str(output), 0o600)
            except OSError:
                pass
        print("Ready. Open in a browser:\n" + str(output))
        return 0

    return _extended_core(cmd_name, args, memory, cmd)


def _extended_core(cmd_name: str, args: argparse.Namespace, memory: Path, cmd: str) -> Optional[int]:
    from . import gate, proposals
    owner = str(config.get(memory, "owner"))

    if cmd_name == "settings":
        if args.key is None:
            for scope, heading in ((config.MEMORY, "Memory settings (sync across machines)"),
                                   (config.HOST, "Host settings (this machine only)")):
                print(heading + ":")
                for s in config.describe_all(memory):
                    if s["scope"] == scope:
                        print("  %s = %s%s\n      %s" % (
                            s["key"],
                            json.dumps(s["value"], ensure_ascii=False),
                            "" if s["modified"] else "  (default)",
                            s["description"],
                        ))
            print("\nTo change a setting: %s settings <key> <value>" % cmd)
            return 0
        canonical = config.resolve_key(args.key)
        if canonical in gate.OWNER_ONLY_SETTINGS and (args.reset or args.value is not None) and not gate.is_interactive_human():
            print(gate.owner_only_message("Changing `%s`" % args.key, cmd))
            return 1
        if args.reset:
            ok, msg = config.reset_value(memory, args.key)
        elif args.value is None:
            matched = [s for s in config.describe_all(memory) if s["key"] == canonical]
            if not matched:
                print("Unknown setting `%s`." % args.key)
                return 1
            print("%s = %s\n%s" % (matched[0]["key"], json.dumps(matched[0]["value"], ensure_ascii=False), matched[0]["description"]))
            return 0
        else:
            ok, msg = config.set_value(memory, args.key, args.value)
        print(msg)
        return 0 if ok else 1

    if cmd_name == "profile":
        from . import profile
        st = profile.status(memory)
        if args.prompt:
            print(profile.prompt(memory, cmd), end="")
            return 0
        if st["exists"]:
            page_path = layout.pages_dir(memory) / (st["page"] + ".md")
            print(page_path.read_text(encoding="utf-8"), end="")
            if st["missing"]:
                print("\nMissing sections: %s." % ", ".join(st["missing"]))
            if not st["always_read"]:
                print("Not listed under `## Always read`: agents will only read it when searched.")
            return 0
        if st["pending"]:
            print("No owner profile yet, but a proposal is pending: %s proposals %s" % (cmd, st["pending"]))
            return 0
        print("You do not have an owner profile yet. Ask an agent to create one using this prompt (`%s profile --prompt`):\n" % cmd)
        print(profile.prompt(memory, cmd), end="")
        return 0

    if cmd_name == "import-origin":
        from . import origins
        if not args.origin:
            print("Ask your cloud assistant this prompt and save its response to a file:\n\n  %s\n" % origins.PROMPT)
            for item in origins.status(memory):
                count = len(item["files"])
                print("%s (`%s`): %s" % (
                    item["name"],
                    item["id"],
                    "nothing imported yet" if not count else "%d imported (%d unread)" % (count, item["unread"]),
                ))
            print("\nThen run: %s import-origin <origin> --file <path>" % cmd)
            return 0
        author = _author_or_owner(args, memory, owner)
        if author is None:
            return 1
        res = origins.import_origin(memory, args.origin, _read_input_text(args.input_file), author)
        print(res.message)
        if res.ok and res.path:
            print("\nGive an agent this prompt to review and propose updates:\n\n" + origins.prompt(memory, res.path, cmd), end="")
        return 0 if res.ok else 1

    if cmd_name == "collect":
        from . import guard
        if args.dry_run:
            if not guard.has_snapshot(memory):
                print("No initial snapshot yet: `%s collect` takes one without editing pages." % cmd)
                return 0
            changes = guard.manual_changes(memory)
            if not changes:
                print("No uncollected manual edits.")
            for ch in changes:
                print("%s — %s" % (ch.page, ch.kind))
            return 0
        author = _author_or_owner(args, memory, owner)
        if author is None:
            return 1
        return _print_result(guard.collect(memory, author))

    if cmd_name == "propose":
        author = args.author_opt
        file_path = args.input_file
        if author is None:
            author = args.from_arg
        elif file_path is None and args.from_arg:
            file_path = args.from_arg
        if not author:
            print("Missing author slug: pass `--from <agent-slug>` or `--author <agent-slug>`.")
            return 2
        raw = _extract_json_list(_read_input_text(file_path))
        if raw is None:
            print("Could not parse proposals: expected a JSON array.")
            return 1
        return _print_received(proposals.receive(memory, raw, author), cmd)

    if cmd_name == "proposals":
        if args.id:
            p = proposals.get_proposal(memory, args.id)
            if p is None:
                print("Proposal '%s' not found." % args.id)
                return 1
            print("%s  (%s, from %s, %s)\n%s\nWhy: %s" % (p.title, p.status, p.author, p.when, p.id, p.why))

            def show_changes(changes_list):
                for ch in changes_list:
                    keys = [k for k in ("body", "append", "summary", "section", "locations", "aliases", "superseded_by") if k in ch]
                    print("\nPage `%s` changes: %s" % (ch.get("page"), ", ".join(keys)))
                    txt = ch.get("body") or ch.get("append")
                    if txt:
                        print("\n".join("  | " + ln for ln in str(txt).splitlines()))
                    for k in ("summary", "section", "locations", "aliases", "superseded_by"):
                        if k in ch:
                            print("  %s: %s" % (k, ch[k]))

            if p.conflicts:
                print("\nConflicts:")
                for side in p.conflicts:
                    print("  %s\"%s\"" % ("%s says: " % side["page"] if side.get("page") else "", side.get("says", "")))
            show_changes(p.changes)
            for num, opt in enumerate(p.options, 1):
                print("\n--- Option %d: %s" % (num, opt.get("title", "")))
                if opt.get("note"):
                    print(opt["note"])
                show_changes(opt.get("changes") or [])
            if p.status == proposals.PENDING:
                if p.options:
                    print("\nTo apply one option: %s accept %s --option <N>\nTo reject: %s reject %s"
                          % (cmd, p.id, cmd, p.id))
                elif p.changes:
                    print("\nTo accept: %s accept %s\nTo reject: %s reject %s" % (cmd, p.id, cmd, p.id))
                else:
                    print("\nAdvisory proposal without concrete edits (`%s reject %s`)." % (cmd, p.id))
            return 0
        items = proposals.list_proposals(memory, None if args.all else proposals.PENDING)
        if not items:
            print("No pending proposals.")
            return 0
        for p in items:
            print("%s  %s  [%s]%s  %s — from %s\n    %s" % (
                p.id,
                p.when,
                p.kind,
                "" if p.status == proposals.PENDING else " (%s)" % p.status,
                p.title,
                p.author,
                p.why,
            ))
        print("\nTo inspect one: %s proposals <id>" % cmd)
        return 0

    if cmd_name in ("accept", "reject"):
        if not gate.is_interactive_human():
            print(gate.owner_only_message("Accepting or rejecting proposals", cmd))
            return 1
        author = args.author or owner
        p = proposals.get_proposal(memory, args.id)
        verb = "accept" if cmd_name == "accept" else "reject"
        if p is not None and p.status == proposals.PENDING and not gate.confirm(
            "You are about to %s '%s', proposed by %s." % (verb, p.title, p.author)
        ):
            print("Cancelled.")
            return 1
        if cmd_name == "accept":
            res = proposals.accept(memory, args.id, author, option=args.option)
        else:
            res = proposals.reject(memory, args.id, author, args.note)
        print(res.message)
        if cmd_name == "accept" and res.ok and res.ids:
            print("To undo: " + " · ".join("%s undo %s --author %s" % (cmd, entry_id, author) for entry_id in res.ids))
        return 0 if res.ok else 1

    if cmd_name == "review":
        from . import review
        if args.prompt:
            sys.stdout.write(review.prompt(memory, full=args.full).rstrip("\n") + "\n")
            return 0
        if args.response:
            if not args.author:
                print("Missing `--author`: who generated the review.")
                return 2
            text = _read_input_text(None if args.response == "-" else args.response)
            return _print_received(review.receive_response(memory, text or "", args.author), cmd)
        run_cmd = str(config.get(memory, "review.command")).strip()
        if run_cmd and (args.run or not args.prompt):
            received, msg = review.run(memory, run_cmd)
            print(msg)
            return _print_received(received, cmd) if received is not None else 1
        if args.run and not run_cmd:
            print("No `review.command` configured. Set it with: %s settings review.command \"<command>\"" % cmd)
            return 1
        last = review.latest(memory)
        print("Last review: %s." % last.get("when") if last else "No memory review recorded yet.")
        print("Memboard never invokes a model on its own without a configured command. Two options:\n"
              "  1. In an agent session, ask for a review via `%s review --prompt` and submit with\n"
              "     `%s review --response <file> --author <agent>`.\n"
              "  2. Configure an automated review command: `%s settings review.command \"<cmd>\"`."
              % (cmd, cmd, cmd))
        return 0

    if cmd_name == "export":
        from . import export
        if not args.agent and not args.format:
            print("Specify `--for <agent>` (`claude-code`, `codex`, `gemini-cli`) or `--format` (%s)."
                  % " | ".join(export.FORMATS))
            return 2
        if args.output:
            output = Path(args.output).expanduser()
        else:
            configured = str(config.get(memory, "export.output")).strip()
            base_dir = Path(configured).expanduser() if configured else (_workshop_dir() / "exported")
            output = base_dir / ("%s-%s" % (memory.resolve().name, args.agent or args.format))
        res = export.export_memory(memory, output, fmt=args.format, agent=args.agent)
        print(res.message)
        for warning in res.warnings or []:
            print("Warning: " + warning)
        return 0 if res.ok else 1

    if cmd_name == "connector":
        author = args.author or "agent"
        err = gate.check_author(memory, author) or _guard_author_slug(author)
        if err:
            print(err, file=sys.stderr)
            return 2
        if args.show:
            local_bin = Path(__file__).resolve().parent.parent / "bin" / "memboard"
            parts = [str(local_bin)] if local_bin.is_file() else [sys.executable, "-m", "memboard"]
            parts += ["connector", "--author", author, "--memory", str(memory)]
            print("Add this MCP server to your desktop app config:\n")
            print(json.dumps({"mcpServers": {"memboard": {"command": parts[0], "args": parts[1:]}}},
                             ensure_ascii=False, indent=2))
            print("\nReplace `%s` with that agent's author slug. Memboard never edits desktop app configs directly." % author)
            return 0
        from . import connector
        return connector.serve_stdio(memory, author)

    if cmd_name == "open":
        from . import serve
        port = args.port if args.port is not None else int(config.get(memory, "view.port"))
        minutes = args.minutes if args.minutes is not None else int(config.get(memory, "view.minutes"))
        try:
            srv = serve.create_server(memory, port=port, minutes=minutes)
        except OSError as exc:
            print("Could not bind local web UI on port %s: %s" % (port or "auto", exc))
            return 1
        print("Memboard UI running at:\n%s\nLoopback only (127.0.0.1). Idle timeout: %d min (or Ctrl+C)."
              % (srv.url, minutes), flush=True)
        try:
            import signal
            signal.signal(signal.SIGTERM, lambda *_: srv.close())
        except (ValueError, OSError, AttributeError):
            pass
        try:
            srv.serve()
        except KeyboardInterrupt:
            pass
        finally:
            srv.close()
        print("Server stopped.")
        return 0

    return None
