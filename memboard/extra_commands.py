"""Additional memory and lifecycle CLI commands: provenance, expiring, updates, index, sessions,
sync, upgrade, handoff, resume, context, before, capture, hook, and shorten.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from . import FORMAT_VERSION, config, gate, guard, layout, paths

COMMANDS = (
    "provenance", "expiring", "updates", "index", "sessions", "sync",
    "upgrade", "handoff", "resume", "context", "before", "capture", "shorten",
)
FORMAT_MARKER = "<!-- memboard format %d -->"


def _command_name() -> str:
    return os.environ.get("MEMBOARD_COMMAND") or os.environ.get("MEMBOARD_COMANDO") or "memboard"


def memory_format(memory: Path) -> int:
    return guard.memory_format(memory)


def template_dir() -> Path:
    from . import TEMPLATE_DIR
    return TEMPLATE_DIR


def register(subparsers, with_memory) -> None:
    prov = with_memory(subparsers.add_parser(
        "provenance",
        help="Show who authored each line span of a page, when, and why.",
    ))
    prov.add_argument("page", metavar="PAGE")

    exp = with_memory(subparsers.add_parser(
        "expiring",
        help="List facts tagged with `(expires YYYY-MM-DD)` that expired or are due soon.",
    ))
    exp.add_argument("--all", action="store_true", help="Include all dated expiry markers.")

    upd = with_memory(subparsers.add_parser(
        "updates",
        help="Show agent edits since you last marked changes as reviewed.",
    ))
    upd.add_argument("--seen", action="store_true", help="Mark current edits as reviewed (owner only).")

    idx = with_memory(subparsers.add_parser(
        "index",
        help="Inspect, rebuild, or drop the disposable per-host SQLite FTS5 search index.",
    ))
    idx.add_argument("--rebuild", action="store_true", help="Drop and rebuild the search index from pages.")
    idx.add_argument("--drop", action="store_true", help="Delete the search index file.")

    sess = with_memory(subparsers.add_parser(
        "sessions",
        help="Build a proposal prompt from local coding agent transcripts (off until `sessions.read` is enabled).",
    ))
    sess.add_argument("--prompt", action="store_true", help="Output the session-analysis prompt.")
    sess.add_argument("--response", metavar="FILE", help="Submit agent JSON proposals from FILE (or `-`).")
    sess.add_argument("--author", "--by", dest="author", help="Author slug for `--response`.")
    sess.add_argument("--all", action="store_true", help="Read all available sessions, not only since last run.")

    sy = with_memory(subparsers.add_parser(
        "sync",
        help="Sync with a connected shared folder or Git replica (default syncs now).",
    ))
    sy.add_argument("--status", action="store_true", help="Show local sync status without syncing.")
    sy.add_argument("--connect", metavar="TARGET", help="Connect a shared folder path or Git remote URL.")
    sy.add_argument("--disconnect", action="store_true", help="Disconnect the shared replica without deleting files.")
    sy.add_argument("--author", "--by", dest="author", help="Author slug recorded on sync commits.")

    upg = with_memory(subparsers.add_parser(
        "upgrade",
        help="Diff your memory rules (`MEMORY.md`) against this version's template, or apply with `--apply`.",
    ))
    upg.add_argument("--apply", action="store_true", help="Update rules atomically (owner only; backup saved).")

    sh = with_memory(subparsers.add_parser(
        "shorten",
        help="Analyze or trim redundant sections in a plugged instruction file (`--prepare`, `--apply`, `--undo`).",
    ))
    sh.add_argument("file", nargs="?", metavar="FILE", help="Instruction file (defaults to plugged personal file).")
    sh.add_argument("--prepare", action="store_true", help="Stage a verified shortened draft without modifying FILE.")
    sh.add_argument("--file", "--from", dest="from_file", metavar="SHORT.md",
                    help="With --prepare: custom shortened text from FILE.")
    sh.add_argument("--apply", action="store_true", help="Write staged draft to FILE (backup saved; owner only).")
    sh.add_argument("--undo", action="store_true", help="Revert FILE to before shortening (owner only).")
    sh.add_argument("--home", metavar="DIR", help=argparse.SUPPRESS)

    hf = with_memory(subparsers.add_parser(
        "handoff",
        help="Leave or close a cross-session work handoff (does not edit pages or index.md).",
    ))
    hf.add_argument("--work", metavar="WORK", help="Work slug (inferred from current directory if omitted).")
    hf.add_argument("--file", "--from", dest="input_file", metavar="FILE", help="Handoff text file (defaults to stdin).")
    hf.add_argument("--author", "--by", dest="author", help="Author slug (defaults to owner if interactive).")
    hf.add_argument("--close", action="store_true", help="Close active handoffs for this work item.")
    hf.add_argument("--note", metavar="TEXT", help="With --close: short closure reason.")

    bef = with_memory(subparsers.add_parser(
        "before",
        help="Show retired facts for a page under `## Before`, or reconstruct the page `--as-of YYYY-MM-DD`.",
    ))
    bef.add_argument("page", metavar="PAGE")
    bef.add_argument("--as-of", metavar="YYYY-MM-DD", help="Reconstruct the page at the end of this date.")

    ctx = with_memory(subparsers.add_parser(
        "context",
        help="Assemble bounded startup context for the current working directory.",
    ))
    ctx.add_argument("--folder", metavar="DIR", help="Target directory (defaults to CWD).")
    ctx.add_argument("--query", metavar="WORDS", default="", help="Include pages matching these query words.")
    ctx.add_argument("--max-chars", type=int, metavar="N", help="Character budget override.")

    res_p = with_memory(subparsers.add_parser(
        "resume",
        help="Read the latest handoff for the current work item (`--hook` runs quietly at SessionStart).",
    ))
    res_p.add_argument("--work", metavar="WORK", help="Work slug (inferred from current directory if omitted).")
    res_p.add_argument("--count", type=int, default=1, metavar="N", help="Number of recent handoffs to show.")
    res_p.add_argument("--all", action="store_true", help="List latest handoff per active work item.")
    res_p.add_argument("--hook", action="store_true", help="Agent SessionStart hook mode (silent on errors).")
    res_p.add_argument("--agent", metavar="AGENT", help="With --hook: agent author slug.")

    cap = with_memory(subparsers.add_parser(
        "capture",
        help="Extract memorable facts from a session transcript (`capture.command`), queueing uncertain items.",
    ))
    cap.add_argument("--session", metavar="FILE", help="Transcript file (Claude Code or Codex JSONL).")
    cap.add_argument("--agent", default="claude-code", metavar="AGENT", help="Source agent of the transcript.")
    cap.add_argument("--author", "--by", dest="author", default="capture", help="Author slug recorded for extracted notes.")
    cap.add_argument("--hook", action="store_true", help="Agent Stop/PreCompact hook mode (spawns asynchronously).")


def run(cmd_name: str, args: argparse.Namespace, memory: Path) -> Optional[int]:
    handlers = {
        "provenance": _provenance,
        "expiring": _expiring,
        "updates": _updates,
        "index": _index,
        "sessions": _sessions,
        "sync": _sync,
        "upgrade": _upgrade,
        "handoff": _handoff,
        "resume": _resume,
        "context": _context,
        "before": _before,
        "capture": _capture,
        "shorten": _shorten,
    }
    fn = handlers.get(cmd_name)
    return fn(args, memory) if fn else None


def _provenance(args: argparse.Namespace, memory: Path) -> int:
    from . import page as pg
    from . import provenance
    name = args.page[:-3] if args.page.endswith(".md") else args.page
    pfile = layout.pages_dir(memory) / (name + ".md")
    if not pg.valid_name(name) or not pfile.is_file():
        print("Page '%s' not found." % args.page)
        return 1
    for span in provenance.for_page(memory, name):
        if span.pre_history:
            who = "pre-history content"
        elif span.action == "manual":
            who = "uncollected manual edit"
        elif not span.author:
            who = "unknown author"
        else:
            mode = {True: ", requested", False: ", agent-initiated"}.get(span.requested, "")
            who = "%s · %s%s%s" % (span.author, span.when, mode, (" — " + span.why) if span.why else "")
        lines = "line %d" % span.start_line if span.start_line == span.end_line else "lines %d–%d" % (span.start_line, span.end_line)
        print("[%s] %s" % (lines, who))
        for ln in span.text.splitlines():
            print("    " + ln)
    return 0


def _expiring(args: argparse.Namespace, memory: Path) -> int:
    from . import provenance
    warn = None if args.all else int(config.get(memory, "expires.warn_days"))
    items = provenance.expiring(memory, warn_days=warn)
    if not items:
        print("No expiring facts recorded." if args.all else "Nothing expired or due within %d days." % warn)
        return 0
    for e in items:
        if e.expired:
            when = "expired %d day%s ago" % (-e.days, "" if e.days == -1 else "s")
        elif e.days == 0:
            when = "expires today"
        else:
            when = "expires in %d day%s" % (e.days, "" if e.days == 1 else "s")
        print("%s (%s) — %s, line %d\n    %s" % (e.date, when, e.page, e.line, e.text))
    return 0


def _updates(args: argparse.Namespace, memory: Path) -> int:
    from . import provenance
    owner = gate.owner_name(memory)
    cmd = _command_name()
    if args.seen:
        if not gate.is_interactive_human():
            print(gate.owner_only_message("Marking updates as reviewed", cmd))
            return 1
        ok, msg = provenance.mark_seen(memory, owner)
        print(msg)
        return 0 if ok else 1
    entries = provenance.unseen(memory, owner)
    marker = provenance.last_seen(memory)
    if not entries:
        print("No new agent edits%s." % (" since %s" % marker["when"] if marker else ""))
        return 0
    print("Agent edits%s:" % (" since %s" % marker["when"] if marker else " not yet reviewed"))
    for e in entries:
        mode = {True: "requested", False: "unsolicited"}.get(e.get("requested"), "")
        print("%s  %s  %s  %s%s%s%s" % (
            e["id"],
            e["when"],
            e["author"],
            e["page"],
            " (new)" if e.get("new") else "",
            " · always read" if e.get("always_read") else "",
            (" · " + mode) if mode else "",
        ))
        if e.get("why"):
            print("    " + e["why"])
    print("\nTo revert one: %s undo <id> --author %s\nTo mark all reviewed: %s updates --seen" % (cmd, owner, cmd))
    return 0


def _index(args: argparse.Namespace, memory: Path) -> int:
    from . import index
    if args.drop or args.rebuild:
        index.clear(memory)
        if args.drop:
            print("Search index deleted. It rebuilds automatically on the next search; pages untouched.")
            return 0
    try:
        built = index.refresh(memory)
    except Exception as exc:
        print("Could not build search index (%s). Keyword search will scan pages directly." % type(exc).__name__)
        return 1
    st = index.status(memory)
    print(
        "Index up to date: %d pages%s.\nLocation: %s (%d KB)."
        % (
            built.get("pages", 0),
            " (with semantic vectors)" if st.get("vectors") else "",
            st.get("path"),
            int(st.get("bytes", 0) / 1024) + 1,
        )
    )
    if not str(config.get(memory, "search.command")).strip():
        print("Keyword search active. Configure semantic vectors via: %s settings search.command \"<program>\"" % _command_name())
    return 0


def _sessions(args: argparse.Namespace, memory: Path) -> int:
    from . import sessions
    cmd = _command_name()
    if args.response:
        if not args.author:
            print("Missing `--author`: who analyzed the sessions.")
            return 2
        err = gate.check_author(memory, args.author)
        if err:
            print(err)
            return 1
        from . import commands, proposals
        text = sys.stdin.buffer.read().decode("utf-8") if args.response == "-" else \
            Path(args.response).expanduser().read_text(encoding="utf-8")
        cap = int(config.get(memory, "review.max_proposals"))
        received = proposals.receive(memory, commands._extract_json_list(text) or [], args.author, limit=cap)
        sessions.record_run(memory, 0, datetime.now())
        return commands._print_received(received, cmd)

    if not config.get(memory, "sessions.read"):
        print(
            "Session reading is disabled (`sessions.read = false`).\n"
            "Enable it to inspect local transcripts and stage proposals:\n"
            "  %s settings sessions.read yes" % cmd
        )
        return 1
    since = None if args.all else sessions.since_last(memory)
    collected = sessions.collect(Path.home(), dict(os.environ), since=since)
    if args.prompt:
        sys.stdout.write(sessions.prompt(memory, collected, cmd).rstrip("\n") + "\n")
        return 0
    counts = sessions.summary(collected)
    if not collected:
        print("No new agent sessions%s." % (" since last run" if since else ""))
        return 0
    by_ag = ", ".join("%d from %s" % (n, ag) for ag, n in sorted(counts.get("by_agent", {}).items()))
    print(
        "Found %d %ssessions (%s) with %d owner messages.\n"
        "Ask an agent to run `%s sessions --prompt` and submit via `%s sessions --response <file> --author <agent>`."
        % (counts.get("sessions", len(collected)), "new " if since else "", by_ag,
           counts.get("owner_messages", 0), cmd, cmd)
    )
    return 0


def _sync(args: argparse.Namespace, memory: Path) -> int:
    from . import sync
    cmd = _command_name()
    if args.connect or args.disconnect:
        if not gate.is_interactive_human():
            print(gate.owner_only_message("Configuring the shared sync replica", cmd))
            return 1
        res = sync.connect(memory, args.connect) if args.connect else sync.disconnect(memory)
        print(res.message)
        return 0 if res.ok else 1
    if args.status:
        st = sync.status(memory)
        last = "\nLast sync: %s" % st["last_sync"] if st.get("last_sync") else ""
        if not st.get("remote") and not st.get("has_git"):
            print(
                "Not connected to a shared replica yet. Connect one with:\n  %s sync --connect <folder>" % cmd
            )
            return 0
        if st.get("kind") == "folder":
            print("Shared folder: %s" % st["remote"])
            if not st.get("reachable"):
                print("Currently unreachable: check mount/folder availability." + last)
            else:
                print("Ahead: %d · behind: %d%s" % (st.get("ahead", 0), st.get("behind", 0), last))
            return 0
        print("Remote: %s" % st["remote"] if st.get("remote") else "Not connected to a shared replica yet.")
        print(
            "Uncommitted: %d · ahead: %d · behind: %d%s"
            % (st.get("uncommitted", 0), st.get("ahead", 0), st.get("behind", 0), last)
        )
        return 0
    owner = gate.owner_name(memory)
    if gate.is_interactive_human():
        author = args.author or owner
    else:
        author = args.author or ""
        err = (None if author else "Missing `--author`: your agent slug.") or gate.check_author(memory, author)
        if err:
            print(err)
            return 1
    res = sync.sync(memory, author)
    print(res.message)
    for rel in res.conflicts:
        print("Kept local copy of conflicting page: " + rel)
    if res.proposals:
        print("Resolve queued conflicts with: %s proposals" % cmd)
    return 0 if res.ok else 1


def _upgrade(args: argparse.Namespace, memory: Path) -> int:
    cmd = _command_name()
    new_rules = (template_dir() / "MEMORY.md").read_text(encoding="utf-8")
    rules_path = layout.rules_path(memory)
    old_rules = rules_path.read_text(encoding="utf-8")
    cur_fmt = memory_format(memory)
    if cur_fmt > FORMAT_VERSION:
        print("This memory targets newer format %d (this version supports up to %d). Upgrade Memboard first."
              % (cur_fmt, FORMAT_VERSION))
        return 1
    if old_rules == new_rules and rules_path.name == layout.RULES_FILE:
        print("Memory rules are already up to date (format %d)." % FORMAT_VERSION)
        return 0
    if not args.apply:
        diff: List[str] = list(difflib.unified_diff(
            old_rules.splitlines(), new_rules.splitlines(),
            str(rules_path.name), "template MEMORY.md", lineterm="", n=1,
        ))
        print("\n".join(diff))
        print("\nFormat %d -> %d. Preserve any custom `-` lines before applying:\n  %s upgrade --apply"
              % (cur_fmt, FORMAT_VERSION, cmd))
        return 0
    if not gate.is_interactive_human():
        print(gate.owner_only_message("Upgrading memory rules", cmd))
        return 1
    try:
        with guard.lock(memory):
            backup = guard.store_object(memory, old_rules)
            guard.write_atomic(rules_path, new_rules)
            guard.write_log_entry(
                memory, datetime.now(), "upgrade", "Memory rules",
                "By %s: upgraded rules to format %d (previous saved in objects/%s)."
                % (gate.owner_name(memory), FORMAT_VERSION, backup),
            )
    except guard.BusyError:
        print(guard.BUSY_MESSAGE)
        return 1
    print("Upgraded memory rules to format %d. Previous rules saved at %s/objects/%s."
          % (FORMAT_VERSION, layout.history_dir(memory).name, backup))
    return 0


def _shorten(args: argparse.Namespace, memory: Path) -> int:
    from . import shorten
    cmd = _command_name()
    home = Path(args.home).expanduser() if args.home else Path.home()
    env = dict(os.environ)
    if sum(1 for flag in (args.prepare, args.apply, args.undo) if flag) > 1:
        print("Choose at most one action: --prepare, --apply, or --undo.")
        return 2
    if args.from_file and not args.prepare:
        print("`--file` only applies together with `--prepare`.")
        return 2
    if (args.apply or args.undo) and not gate.is_interactive_human():
        print(gate.owner_only_message("Shortening an instruction file" if args.apply else "Undoing shorten", cmd))
        return 1
    if args.undo and args.file:
        target = Path(args.file).expanduser()
        if not target.is_file():
            print("File '%s' does not exist." % args.file)
            return 1
    else:
        target, err = shorten.choose_file(memory, home, env, args.file)
        if target is None:
            print(err)
            return 1
    if args.undo:
        res = shorten.undo_shortened(memory, target, home, gate.owner_name(memory, home, env))
        print(res.message)
        for w in res.warnings:
            print("Warning: " + w)
        return 0 if res.ok else 1
    if args.apply:
        res = shorten.apply_shortened(memory, target, home, gate.owner_name(memory, home, env), env)
        print(res.message)
        if res.ok and res.backup:
            print("Backup saved: %s" % res.backup)
            print("To undo: %s shorten %s --undo" % (cmd, shorten._display_path(target.resolve(), home)))
        return 0 if res.ok else 1
    insp = shorten.inspect(memory, target, home, env)
    if not args.prepare:
        print(shorten.format_inspection(insp, cmd))
        return 0
    custom = None
    if args.from_file:
        src = Path(args.from_file).expanduser()
        if not src.is_file():
            print("File '%s' does not exist." % args.from_file)
            return 1
        custom = src.read_text(encoding="utf-8")
    prep = shorten.prepare(memory, insp, custom)
    print(shorten.format_prepared(insp, prep, cmd))
    return 0 if prep.ok else 1


def _work_slug(args: argparse.Namespace) -> Optional[str]:
    from . import handoff
    if args.work:
        slug = handoff.slug_of(args.work)
        if slug is None:
            print("Invalid work slug '%s': use lowercase ASCII letters, digits, and hyphens." % args.work[:80])
        return slug
    slug = handoff.work_of()
    if slug is None:
        print("Cannot infer work name from current folder; pass `--work <slug>`.")
    return slug


def _handoff(args: argparse.Namespace, memory: Path) -> int:
    from . import commands, handoff
    cmd = _command_name()
    author = commands._author_or_owner(args, memory, gate.owner_name(memory))
    if author is None:
        return 1
    work = _work_slug(args)
    if work is None:
        return 1
    if args.close:
        res = handoff.close(memory, author, work, args.note)
        print(res.message)
        return 0 if res.ok else 1
    text = commands._read_input_text(args.input_file)
    if text is None:
        print("Missing handoff body: pass `--file <path>` or pipe stdin.\n\n" + handoff.TEMPLATE)
        return 1
    res = handoff.leave(memory, author, text, work=work, folder=handoff.current_dir())
    print(res.message)
    if res.ok:
        print("Next session can inspect it via: %s resume --work %s" % (cmd, work))
    return 0 if res.ok else 1


def _resume(args: argparse.Namespace, memory: Path) -> int:
    from . import handoff
    cmd = _command_name()
    all_works = handoff.works(memory)
    if args.all:
        if not all_works:
            print("No active handoffs.")
            return 0
        for row in all_works:
            print(handoff.format_one_line(row))
        print("\nInspect one in full: %s resume --work <slug>" % cmd)
        return 0
    work = _work_slug(args)
    if work is None:
        return 1
    found = handoff.for_work(memory, work, max(1, args.count))
    if not found:
        print("No handoffs found for '%s'." % work)
        if all_works:
            print("Active works: %s. List them with `%s resume --all`."
                  % (", ".join(str(w["work"]) for w in all_works[:12]), cmd))
        return 0
    closure = handoff.closure_of(memory, work)
    if closure is not None:
        print(handoff.format_closure(closure) + " Latest handoff before closure:\n")
    print("\n\n---\n\n".join(handoff.format_handoff(item) for item in found))
    return 0


def _before(args: argparse.Namespace, memory: Path) -> int:
    from . import commands, when
    from . import page as pg
    name = args.page[:-3] if args.page.endswith(".md") else args.page
    if not pg.valid_name(name):
        print("Invalid page slug '%s': use lowercase ASCII letters, digits, and hyphens." % args.page)
        return 2
    if args.as_of:
        target = commands._parse_iso_date(args.as_of)
        if target is None:
            return 2
        snap = when.as_of(memory, name, target)
        print(when.format_as_of(name, target, snap))
        return 0 if snap is not None else 1
    print(when.format_timeline(name, when.timeline(memory, name)))
    return 0


def _context(args: argparse.Namespace, memory: Path) -> int:
    from . import context
    folder = Path(args.folder).expanduser() if args.folder else Path.cwd()
    if args.max_chars is not None and args.max_chars < 0:
        print("`--max-chars` must be zero or positive.")
        return 2
    built = context.build(memory, folder=folder, query=args.query or "", max_chars=args.max_chars)
    if not built.text:
        print("No pages match %s. Search with: %s search <words>" % (folder, _command_name()))
        return 0
    print(built.text)
    return 0


def _capture(args: argparse.Namespace, memory: Path) -> int:
    from . import capture
    if not args.session:
        print("Missing `--session <file>`.")
        return 2
    res = capture.capture(memory, Path(args.session).expanduser(), author=args.author, agent=args.agent)
    print(res.message)
    return 0


def capture_in_hook(args: argparse.Namespace) -> int:
    """Stop/PreCompact agent hook: spawn detached capture without delaying exit."""
    try:
        from . import capture
        memory = paths.locate(getattr(args, "memory", None))
        if memory is None or not paths.is_memory(memory):
            return 0
        payload: dict = {}
        if sys.stdin is not None and not sys.stdin.isatty():
            raw = sys.stdin.buffer.read(1 << 20)
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw.strip() else {}
            except ValueError:
                parsed = {}
            payload = parsed if isinstance(parsed, dict) else {}
        env = dict(os.environ)
        pkg_root = str(Path(__file__).resolve().parent.parent)
        env["PYTHONPATH"] = os.pathsep.join([pkg_root] + [p for p in [env.get("PYTHONPATH", "")] if p])
        capture.in_hook(payload, memory, [sys.executable, "-m", "memboard"], env)
    except Exception:
        pass
    return 0


def resume_in_hook(args: argparse.Namespace) -> int:
    """SessionStart agent hook: output active handoff/context silently on failure."""
    try:
        from . import hook
        memory = paths.locate(getattr(args, "memory", None))
        if memory is None or not paths.is_memory(memory):
            return 0
        payload: dict = {}
        if sys.stdin is not None and not sys.stdin.isatty():
            raw = sys.stdin.buffer.read(1 << 20)
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw.strip() else {}
            except ValueError:
                parsed = {}
            payload = parsed if isinstance(parsed, dict) else {}
        text = hook.on_start(memory, payload, _command_name(), args.agent, dict(os.environ))
        if text:
            line = text.rstrip("\n") + "\n"
            buf = getattr(sys.stdout, "buffer", None)
            if buf is not None:
                buf.write(line.encode("utf-8"))
                buf.flush()
            else:
                sys.stdout.write(line)
    except Exception:
        pass
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    from . import hook, start
    home = Path(args.home).expanduser() if args.home else Path.home()
    env = dict(os.environ)
    cmd = args.command or start.local_command(home, env)
    shown = cmd or "memboard"
    if args.remove:
        ok, msg = hook.uninstall(home, env)
        print(msg)
        return 0 if ok else 1
    st = hook.status(home, env)
    if not st["has_agent"]:
        print("Claude Code was not found on this machine.")
        return 1
    if st["warning"]:
        print(st["warning"])
        return 1
    try:
        mem_arg = os.path.abspath(str(Path(args.memory).expanduser())) if args.memory else None
        for_hook = cmd or ""
        if not args.command and for_hook == "memboard":
            found = shutil.which("memboard", path=env.get("PATH"))
            if found:
                for_hook = start._display_path(Path(found), home)
        line = hook.command_line(for_hook, mem_arg, home=home)
        cap_line = hook.capture_command_line(for_hook, mem_arg, home=home) if args.capture else None
    except hook.HookError as exc:
        print(exc)
        return 1
    if args.apply:
        ok, msg = hook.install(line, home, env, capture_line=cap_line)
        print(msg)
        if ok:
            print("Takes effect in your next Claude Code session. Remove with: %s hook --remove" % shown)
        return 0 if ok else 1
    desc = "Injects active handoffs and folder context at session start cleanly without printing errors."
    if st["installed"] and st["command"] == line:
        print("Claude Code already has this hook in %s.\n%s\nRemove with: %s hook --remove"
              % (st["file"], desc, shown))
        return 0
    if st["installed"]:
        print("Claude Code has a Memboard hook in %s:\n  %s\nProposed:\n  %s"
              % (st["file"], st["command"], line))
    else:
        print("Claude Code hook is not installed.\n%s\n\nWould add to %s:\n  %s"
              % (desc, st["file"], line))
    print("\nNo changes made. Install with: %s hook --apply%s"
          % (shown, " --memory " + args.memory if args.memory else ""))
    return 0
