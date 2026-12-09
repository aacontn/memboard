"""Work handoffs between sessions: leave where a task left off and resume cleanly in the next session.

Stored as append-only JSONL under `handoffs/<work>.jsonl` (or legacy `traspasos/<work>.jsonl`). Secrets are
redacted before writing and again on read. Closing a work appends a `closed: True` entry without deleting history.
"""
from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from . import guard, layout
from . import page as pg
from .redact import redact

DIR_NAME = layout.HANDOFFS_DIR
MAX_CHARS = 6000
NOTE_CAP = 400
TEMPLATE = (
    "Goal: what we are trying to achieve.\n"
    "Done: what is finished and verified.\n"
    "Next: the concrete next step.\n"
    "Watch: caveats, constraints, or unverified assumptions.\n"
    "Files: paths relevant to continuing."
)
BUSY_MESSAGE = "Could not save handoff: another agent is writing; try again."

_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass
class HandoffResult:
    ok: bool
    message: str
    id: Optional[str] = None
    work: Optional[str] = None
    redacted: List[str] = field(default_factory=list)


# --- Work naming ---

def slug_of(text: str) -> Optional[str]:
    slug = _NON_SLUG_RE.sub("-", pg.normalize(text or "")).strip("-")
    return slug if slug and pg.valid_name(slug) else None


def current_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    """Current working directory, preserving symlink name if `PWD` resolves to the same directory."""
    env = os.environ if env is None else env
    real = Path(os.getcwd())
    pwd = env.get("PWD")
    if pwd:
        try:
            if os.path.isabs(pwd) and os.path.samefile(pwd, str(real)):
                return Path(pwd)
        except OSError:
            pass
    return real


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(str(a), str(b))
    except OSError:
        return a == b


def work_of(folder: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """Infer the work slug from the nearest enclosing git repository or the folder name (`None` for home/root)."""
    folder = Path(folder) if folder is not None else current_dir(env)
    home = Path.home()
    for cand in [folder] + list(folder.parents):
        if _same(cand, home):
            break
        if (cand / ".git").exists():
            return slug_of(cand.name)
    if _same(folder, home) or folder.parent == folder:
        return None
    return slug_of(folder.name)


def _short_folder(folder: Path) -> str:
    txt, home_str = str(folder), str(Path.home())
    if txt == home_str or txt.startswith(home_str + os.sep):
        return "~" + txt[len(home_str):]
    return txt


# --- Leave & close ---

def leave(memory: Path, author: str, text: Optional[str], work: Optional[str] = None,
          folder: Optional[Path] = None, now: Optional[datetime] = None) -> HandoffResult:
    """Append a handoff entry for `work`. Never modifies pages or `history/`."""
    err = guard.check_memory(memory) or guard.check_author_slug(author)
    if err:
        return HandoffResult(False, err)
    if work is not None and not pg.valid_name(work):
        return HandoffResult(
            False, "Invalid work name '%s': use lowercase ASCII letters, digits, and hyphens (e.g. `my-app`)." % work[:80]
        )
    if work is None:
        work = work_of(folder)
        if work is None:
            return HandoffResult(
                False, "Could not infer work name from this directory; pass `--work <slug>` (e.g. `my-app`)."
            )
    text = (text or "").strip()
    if not text:
        return HandoffResult(False, "Handoff text is empty. Suggested structure:\n\n" + TEMPLATE)
    if len(text) > MAX_CHARS:
        return HandoffResult(
            False, "Handoff is too long (%d chars, limit %d): summarize goal, done, next, caveats, files." % (len(text), MAX_CHARS)
        )
    cleaned, found_secrets = redact(text)
    now = now or datetime.now()
    entry: Dict[str, str] = {
        "id": "%s-%s" % (now.strftime("%Y%m%d-%H%M%S"), secrets.token_hex(2)),
        "when": now.strftime("%Y-%m-%d %H:%M"),
        "author": author,
        "work": work,
        "text": cleaned,
    }
    if folder is not None:
        entry["folder"] = redact(_short_folder(Path(folder)))[0]
    if not _append_jsonl(memory, work, entry):
        return HandoffResult(False, BUSY_MESSAGE)
    msg = "Saved handoff for '%s'. The next session will see it at startup." % work
    if found_secrets:
        msg += " " + guard.redaction_notice(found_secrets)
    return HandoffResult(True, msg, id=entry["id"], work=work, redacted=found_secrets)


def _append_jsonl(memory: Path, work: str, entry: Dict[str, object]) -> bool:
    try:
        with guard.lock(memory):
            dest = layout.handoffs_dir(memory)
            dest.mkdir(parents=True, exist_ok=True)
            with open(str(dest / (work + ".jsonl")), "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except guard.BusyError:
        return False
    return True


def close(memory: Path, author: str, work: str, note: Optional[str] = None,
          now: Optional[datetime] = None) -> HandoffResult:
    """Mark `work` as closed so it stops surfacing at session start without deleting history."""
    err = guard.check_memory(memory) or guard.check_author_slug(author)
    if err:
        return HandoffResult(False, err)
    if not isinstance(work, str) or not pg.valid_name(work):
        return HandoffResult(
            False, "Invalid work name '%s': use lowercase ASCII letters, digits, and hyphens." % str(work)[:80]
        )
    entries = _read_work_file(layout.handoffs_dir(memory) / (work + ".jsonl"))
    if not any(not e.get("closed") for e in entries):
        return HandoffResult(False, "No handoffs exist for '%s'; nothing to close." % work)
    if entries[-1].get("closed"):
        return HandoffResult(True, "'%s' is already closed." % work, work=work)
    now = now or datetime.now()
    entry: Dict[str, object] = {
        "id": "%s-%s" % (now.strftime("%Y%m%d-%H%M%S"), secrets.token_hex(2)),
        "when": now.strftime("%Y-%m-%d %H:%M"),
        "author": author,
        "work": work,
        "closed": True,
    }
    redacted_list: List[str] = []
    cleaned_note = " ".join((note or "").split())
    if cleaned_note:
        entry["note"], redacted_list = redact(cleaned_note[:NOTE_CAP])
    if not _append_jsonl(memory, work, entry):
        return HandoffResult(False, BUSY_MESSAGE)
    return HandoffResult(
        True,
        "'%s' marked closed: hidden from startup and active lists while preserving history." % work,
        id=str(entry["id"]), work=work, redacted=redacted_list,
    )


# --- Resume & inspect ---

def _timestamp_key(entry: dict) -> str:
    return str(entry.get("id") or "")[:15]


def _read_work_file(path: Path) -> List[dict]:
    try:
        raw = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return []
    out: List[dict] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        norm = layout.normalize_handoff_entry(rec)
        if norm.get("closed") is True or (isinstance(norm.get("text"), str) and norm["text"].strip()):
            norm["work"] = path.stem
            out.append(norm)
    out.sort(key=_timestamp_key)
    return out


def for_work(memory: Path, work: str, count: int = 1) -> List[dict]:
    """Return latest `count` open/closed handoff entries (excluding closure records), newest first."""
    if not pg.valid_name(work):
        return []
    entries = [e for e in _read_work_file(layout.handoffs_dir(memory) / (work + ".jsonl")) if not e.get("closed")]
    return list(reversed(entries))[:max(1, count)]


def closure_of(memory: Path, work: str) -> Optional[dict]:
    if not pg.valid_name(work):
        return None
    entries = _read_work_file(layout.handoffs_dir(memory) / (work + ".jsonl"))
    return entries[-1] if entries and entries[-1].get("closed") else None


def latest(memory: Path, work: str) -> Optional[dict]:
    """Return the latest handoff of an open work, or `None` if absent or closed."""
    if closure_of(memory, work) is not None:
        return None
    found = for_work(memory, work, 1)
    return found[0] if found else None


def works(memory: Path) -> List[dict]:
    """Return the latest handoff for each open work, newest first, including entry counts."""
    folder = layout.handoffs_dir(memory)
    if not folder.is_dir():
        return []
    out: List[dict] = []
    for path in sorted(folder.glob("*.jsonl")):
        if not pg.valid_name(path.stem):
            continue
        entries = _read_work_file(path)
        if not entries or entries[-1].get("closed"):
            continue
        open_entries = [e for e in entries if not e.get("closed")]
        out.append(dict(open_entries[-1], count=len(open_entries)))
    out.sort(key=_timestamp_key, reverse=True)
    return out


def ago(when: str, now: Optional[datetime] = None) -> str:
    try:
        day = datetime.strptime(str(when)[:10], "%Y-%m-%d").date()
    except ValueError:
        return ""
    days = ((now or datetime.now()).date() - day).days
    if days <= 0:
        return "today"
    return "yesterday" if days == 1 else "%d days ago" % days


def days_since(when: str, now: Optional[datetime] = None) -> Optional[int]:
    try:
        day = datetime.strptime(str(when)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return max(((now or datetime.now()).date() - day).days, 0)


def format_closure(closure: dict, now: Optional[datetime] = None) -> str:
    when = str(closure.get("when") or "")
    rel = ago(when, now)
    msg = "'%s' was marked closed%s by %s" % (
        closure.get("work") or "",
        " on %s%s" % (when, " (%s)" % rel if rel else "") if when else "",
        closure.get("author") or "unknown",
    )
    note = redact(str(closure.get("note") or "").strip())[0]
    return msg + (" — " + note if note else "") + "."


def format_handoff(handoff_entry: dict, now: Optional[datetime] = None) -> str:
    author = str(handoff_entry.get("author") or "unknown")
    when = str(handoff_entry.get("when") or "")
    head = "Where '%s' left off — by %s" % (handoff_entry.get("work") or "", author)
    if when:
        rel = ago(when, now)
        head += " on %s%s" % (when, " (%s)" % rel if rel else "")
    if handoff_entry.get("folder"):
        head += ", from %s" % handoff_entry["folder"]
    return "%s.\nReported by the previous session; verify before relying on it.\n\n%s" % (
        head, redact(str(handoff_entry.get("text") or "").strip())[0],
    )


def format_one_line(handoff_entry: dict, now: Optional[datetime] = None) -> str:
    rel = ago(str(handoff_entry.get("when") or ""), now)
    first = next((ln.strip() for ln in str(handoff_entry.get("text") or "").splitlines() if ln.strip()), "")
    if len(first) > 120:
        first = first[:117].rstrip() + "…"
    return "%s — %s%s: %s" % (
        handoff_entry.get("work") or "",
        handoff_entry.get("author") or "unknown",
        ", " + rel if rel else "",
        redact(first)[0],
    )
