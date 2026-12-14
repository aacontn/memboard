"""Agent authorization gate: enforces what agents may write directly and what requires human approval.

`guard.py` handles safe atomic writes; `gate.py` enforces WHO may write WHAT when invoked by an agent
through the CLI or MCP connector (the local web UI belongs to the human owner and calls `guard.py` directly):
- Agents cannot sign with the owner's author name.
- Pages in `Always read` (read by every agent at startup) can only be edited by the owner: agent edits to
  existing `Always read` pages are queued as proposals. New pages requesting `Always read` are written to
  the default section so they are immediately indexed, and moving them into `Always read` is proposed.
- Agents cannot undo owner-signed edits or edits to `Always read` pages.
- Accepting/rejecting proposals and changing owner/command settings require the human owner.
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import config, guard, layout
from . import page as pg

OWNER_ONLY_SETTINGS = (
    "owner",
    "sessions.read",
    "review.command",
    "search.command",
    "capture.command",
    "capture.mode",
)


def owner_name(memory: Path, home: Optional[Path] = None, env: Optional[Dict[str, str]] = None) -> str:
    """Return the configured owner author slug for `memory`."""
    try:
        return str(config.get(Path(memory), "owner", home, env))
    except Exception:
        return "owner"


def is_interactive_human() -> bool:
    """True when both stdin and stdout are attached to an interactive terminal."""
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty() and sys.stdout is not None and sys.stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def confirm(prompt: str) -> bool:
    """Prompt the human owner on the terminal; only `'yes'` confirms."""
    try:
        reply = input(prompt + " Type 'yes' to continue: ")
    except (EOFError, KeyboardInterrupt, OSError):
        return False
    return reply.strip().lower() in ("yes", "si", "sí")


def check_author(
    memory: Path,
    author: str,
    home: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """Return an error string if an agent attempts to sign as the owner, or `None` if allowed."""
    if isinstance(author, str) and author.strip() and author.strip() == owner_name(memory, home, env):
        return (
            "Author '%s' belongs to the memory owner, and agents cannot sign on their behalf: "
            "pass your agent slug, for example `claude-code` or `codex`." % author.strip()
        )
    return None


def owner_only_message(what: str, command: str = "memboard") -> str:
    return (
        "%s is reserved for the owner: do it from the web UI (`%s open`) or by running this command "
        "yourself in an interactive terminal. Agents cannot perform this on your behalf." % (what, command)
    )


def _always_read_names(memory: Path) -> List[str]:
    try:
        return pg.read_index(Path(memory)).names(pg.ALWAYS_READ)
    except OSError:
        return []


def touches_always_read(memory: Path, name: str, section: Optional[str] = None) -> bool:
    """True if `name` is currently in `Always read` or `section` requests moving it there."""
    if section is not None and pg.is_always_read(" ".join(section.split()).lstrip("# ").strip()):
        return True
    return name in _always_read_names(memory)


def _same_content(memory: Path, name: str, plan: guard._Plan) -> bool:
    if plan.before is None:
        return False
    before_page, after_page = pg.read_text(name, plan.before), pg.read_text(name, plan.after)
    auto_keys = ("updated", "authors")
    if before_page.body.strip() != after_page.body.strip():
        return False
    if {k: v for k, v in before_page.fields.items() if k not in auto_keys} != {
        k: v for k, v in after_page.fields.items() if k not in auto_keys
    }:
        return False
    idx_path = layout.index_path(memory)
    return plan.index == (guard.read_text_file(idx_path) if idx_path.is_file() else "")


def _find_page_file(memory: Path, name: str) -> Optional[Path]:
    for folder in (memory / layout.PAGES_DIR, memory / layout.LEGACY_PAGES_DIR):
        p = folder / (name + ".md")
        if p.is_file():
            return p
    return None


def _target_always_section_name(memory: Path) -> str:
    try:
        for title, _ in pg.read_index(memory).sections:
            if pg.is_always_read(title):
                return title
    except OSError:
        pass
    return pg.ALWAYS_READ


def _propose_move_to_always_read(
    memory: Path,
    name: str,
    title: str,
    author: str,
    why: str,
    requested: bool,
    now: datetime,
) -> Tuple[Optional[str], str]:
    from . import proposals

    page_path = _find_page_file(memory, name)
    if page_path is None:
        return None, "the page does not exist"
    existing_prop = proposals.pending_always_read(memory).get(name)
    if existing_prop is not None:
        existing_prop.digests = {name: guard.digest(guard.read_text_file(page_path))}
        existing_prop.when = now.strftime("%Y-%m-%d %H:%M")
        proposals._save(memory, existing_prop)
        return existing_prop.id, ""
    explanation = " ".join((why or "").split()) or "No reason provided."
    explanation += (
        (" According to %s, you requested this." % author)
        if requested
        else (" Proposed by %s on its own." % author)
    )
    explanation += (
        " The page is already written and indexed; accepting moves it into 'Always read' so every agent "
        "opens it at startup."
    )
    target_sec = _target_always_section_name(memory)
    received = proposals.receive(
        memory,
        [{
            "kind": "cleanup",
            "title": "%s wants every agent to read '%s' at startup" % (author, title),
            "why": explanation,
            "pages": [name],
            "changes": [{"page": name, "section": target_sec}],
        }],
        author,
        now=now,
        distinct=True,
    )
    if received.saved:
        return received.saved[0].id, ""
    return None, received.discarded[0] if received.discarded else "Could not save proposal."


def _write_outside_and_propose_always_read(
    memory: Path,
    name: str,
    author: str,
    body: Optional[str],
    *,
    append: Optional[str],
    summary: Optional[str],
    locations: Optional[List[str]],
    superseded_by: Optional[str],
    why: str,
    requested: bool,
    replace: Optional[str],
    with_line: Optional[str],
    until: Optional[str],
    aliases: Optional[List[str]],
    now: datetime,
) -> guard.NoteResult:
    has_payload = any(v is not None for v in (body, append, summary, locations, superseded_by, replace, aliases))
    exists = _find_page_file(memory, name) is not None
    written: Optional[guard.NoteResult] = None
    if has_payload or not exists:
        written = guard.note(
            memory,
            name,
            author,
            body,
            append=append,
            summary=summary,
            locations=locations,
            section=None,
            superseded_by=superseded_by,
            why=why,
            requested=requested,
            now=now,
            replace=replace,
            with_line=with_line,
            until=until,
            aliases=aliases,
        )
        if not written.ok:
            return written
    page_path = _find_page_file(memory, name)
    try:
        title = pg.read(page_path).title if page_path is not None else name
    except OSError:
        title = name
    current_sec = ""
    try:
        current_sec = pg.read_index(memory).section_of(name) or ""
    except OSError:
        pass
    prop_id, reason = _propose_move_to_always_read(memory, name, title, author, why, requested, now)
    if written is not None and written.id:
        msg = ("Created new page '%s'" if written.created else "Updated page '%s'") % title
        msg += (" under '%s'" % current_sec if current_sec else "") + ": visible in the index."
    else:
        msg = "Content of '%s' is unchanged." % title
    if prop_id:
        msg += (
            " Moving it into 'Always read' requires owner approval: saved proposal %s." % prop_id
        )
    else:
        msg += " Could not queue proposal to move into 'Always read': %s." % reason.rstrip(".")
    redacted = written.redacted if written is not None else []
    if redacted:
        msg += " " + guard.redaction_notice(redacted)
    return guard.NoteResult(
        bool(prop_id) or bool(written and written.id),
        msg,
        page=name,
        id=written.id if written is not None else None,
        created=bool(written and written.created),
        redacted=redacted,
        warnings=written.warnings if written is not None else [],
        proposal=prop_id,
    )


def note(
    memory: Path,
    name: str,
    author: str,
    body: Optional[str] = None,
    *,
    append: Optional[str] = None,
    summary: Optional[str] = None,
    locations: Optional[List[str]] = None,
    section: Optional[str] = None,
    superseded_by: Optional[str] = None,
    why: str = "",
    requested: bool = False,
    replace: Optional[str] = None,
    with_line: Optional[str] = None,
    until: Optional[str] = None,
    aliases: Optional[List[str]] = None,
    home: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    now: Optional[datetime] = None,
) -> guard.NoteResult:
    """Agent-gated `guard.note`: protects owner identity and converts `Always read` edits into proposals."""
    memory = Path(memory)
    now = now or datetime.now()
    err = guard.check_memory(memory) or check_author(memory, author, home, env)
    if err:
        return guard.NoteResult(False, err, page=name or "")
    if not pg.valid_name(name or "") or not touches_always_read(memory, name, section):
        return guard.note(
            memory,
            name,
            author,
            body,
            append=append,
            summary=summary,
            locations=locations,
            section=section,
            superseded_by=superseded_by,
            why=why,
            requested=requested,
            now=now,
            replace=replace,
            with_line=with_line,
            until=until,
            aliases=aliases,
        )
    if name not in _always_read_names(memory):
        return _write_outside_and_propose_always_read(
            memory,
            name,
            author,
            body,
            append=append,
            summary=summary,
            locations=locations,
            superseded_by=superseded_by,
            why=why,
            requested=requested,
            replace=replace,
            with_line=with_line,
            until=until,
            aliases=aliases,
            now=now,
        )

    plan = guard._prepare(
        memory,
        name,
        author,
        body,
        append,
        summary,
        locations,
        section,
        superseded_by,
        why,
        now,
        replace,
        with_line,
        until,
        aliases=aliases,
    )
    if isinstance(plan, guard.NoteResult):
        return plan
    if plan.after == plan.before or _same_content(memory, name, plan):
        return guard._no_change(plan, name)

    from . import proposals

    change: dict = {"page": name}
    if replace is not None:
        body = pg.read_text(name, plan.after).body
    for field_name, val in (
        ("body", body),
        ("append", append),
        ("summary", summary),
        ("section", section),
        ("locations", locations),
        ("aliases", aliases),
        ("superseded_by", superseded_by),
    ):
        if val is not None:
            change[field_name] = val
    explanation = " ".join((why or "").split()) or "No reason provided."
    explanation += (
        (" According to %s, you requested this." % author)
        if requested
        else (" Proposed by %s on its own." % author)
    )
    received = proposals.receive(
        memory,
        [{
            "kind": "other",
            "title": "%s wants to edit '%s' in 'Always read'" % (author, plan.title),
            "why": explanation,
            "pages": [name],
            "changes": [change],
        }],
        author,
        now=now,
        distinct=True,
    )
    if not received.saved:
        reason = received.discarded[0] if received.discarded else "Could not save proposal."
        return guard.NoteResult(
            False,
            "Did not edit '%s': pages read by every agent at startup can only be edited by the owner, "
            "and saving as a proposal failed: %s" % (name, reason),
            page=name,
            redacted=plan.redacted,
            warnings=plan.warnings,
        )
    prop_id = received.saved[0].id
    msg = (
        "Not written directly: '%s' is read by every agent at startup and can only be modified by the owner. "
        "Queued as proposal %s for owner review." % (plan.title, prop_id)
    )
    if plan.redacted:
        msg += " " + guard.redaction_notice(plan.redacted)
    return guard.NoteResult(
        True,
        msg,
        page=name,
        created=plan.created,
        redacted=plan.redacted,
        warnings=plan.warnings,
        proposal=prop_id,
    )


def undo(
    memory: Path,
    entry_id: Optional[str],
    author: str,
    home: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    now: Optional[datetime] = None,
) -> guard.NoteResult:
    """Agent-gated `guard.undo`: blocks undoing owner-signed edits or pages in `Always read`."""
    memory = Path(memory)
    err = guard.check_memory(memory) or check_author(memory, author, home, env)
    if err:
        return guard.NoteResult(False, err)
    entries = guard.read_entries(memory)
    undone = {e.get("undoes") for e in entries if e.get("undoes")}
    if entry_id is None:
        candidates = [e for e in entries if e.get("action") in guard.UNDOABLE and e.get("id") not in undone]
        entry = candidates[-1] if candidates else None
    else:
        entry = next((e for e in entries if e.get("id") == entry_id), None)
    if entry is not None:
        if entry.get("author") == owner_name(memory, home, env):
            return guard.NoteResult(
                False,
                "Edit %s was signed by the owner: agents cannot undo owner edits." % entry.get("id"),
                page=str(entry.get("page") or ""),
            )
        if str(entry.get("page") or "") in _always_read_names(memory):
            return guard.NoteResult(
                False,
                "'%s' is in 'Always read': reverting it requires the owner." % entry.get("page"),
                page=str(entry.get("page") or ""),
            )
    return guard.undo(memory, entry.get("id") if entry is not None else entry_id, author, now=now)
