"""Sync a memory across machines through a shared replica.

A shared replica can be either:
- A regular directory (external drive, Google Drive, iCloud, Dropbox, SMB share): handled by
  `folder_sync.py` without requiring Git.
- A Git remote URL (or bare Git repository directory): handled here by committing local edits,
  fetching the remote branch, merging without data loss, and pushing the result.

When a page was edited on both machines, this machine's version stays in place and a conflict
proposal with both options is queued so the human owner can choose. A memory connects to at most
one shared replica at a time.

Safety invariants:
- Never runs `--force`.
- Never prompts interactively for credentials or opens an editor (fails cleanly if credentials are missing).
- Refuses to merge two unrelated memories created independently.
- Preserves every version in `history/objects/` (and Git history) so nothing written is ever lost.
- Invokes the system `git` binary directly without a shell and with bounded timeouts.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

from . import guard, layout, proposals
from . import page as pg
from .redact import redact

REMOTE = "memboard"
BRANCH = "main"
LOG_COMMIT_PREFIX = "Record sync in log"
LEGACY_LOG_COMMIT_PREFIX = "Anota la sincronización"
SYNCED_MARKER = "memboard-synced"
LEGACY_SYNCED_MARKER = "memboard-sincronizado"
LOCAL_TIMEOUT = 60
NETWORK_TIMEOUT = 120

ATTRIBUTES = [
    "log.md merge=union",
    "bitacora.md merge=union",
    "history/log.jsonl merge=union",
    "historial/registro.jsonl merge=union",
    "proposals/reviews.jsonl merge=union",
    "propuestas/revisiones.jsonl merge=union",
    "propuestas/suenos.jsonl merge=union",
    "handoffs/*.jsonl merge=union",
    "traspasos/*.jsonl merge=union",
    "* text=auto eol=lf",
]
IGNORE = [
    "history/.lock",
    "historial/.candado",
    "*.memboard-tmp",
    ".DS_Store",
    ".local/",
    ".equipo/",
]
APPEND_ONLY = (
    "log.md",
    "bitacora.md",
    "history/log.jsonl",
    "historial/registro.jsonl",
    "proposals/reviews.jsonl",
    "propuestas/revisiones.jsonl",
    "propuestas/suenos.jsonl",
)


def _is_append_only(rel_path: str) -> bool:
    """True for files whose lines/entries are strictly append-only and merged by union."""
    return rel_path in APPEND_ONLY or (
        (rel_path.startswith("handoffs/") or rel_path.startswith("traspasos/"))
        and rel_path.endswith(".jsonl")
    )


def _is_log_file(rel_path: str) -> bool:
    return rel_path in (layout.LOG_FILE, layout.LEGACY_LOG_FILE)


def _is_index_file(rel_path: str) -> bool:
    return rel_path in (layout.INDEX_FILE, layout.LEGACY_INDEX_FILE)


def _is_settings_file(rel_path: str) -> bool:
    return rel_path in (layout.SETTINGS_FILE, layout.LEGACY_SETTINGS_FILE)


def _is_history_path(rel_path: str) -> bool:
    return rel_path.startswith(layout.HISTORY_DIR + "/") or rel_path.startswith(layout.LEGACY_HISTORY_DIR + "/")


def _is_page_path(rel_path: str) -> bool:
    return (
        (rel_path.startswith(layout.PAGES_DIR + "/") or rel_path.startswith(layout.LEGACY_PAGES_DIR + "/"))
        and rel_path.endswith(".md")
        and rel_path.count("/") == 1
    )


def _is_proposal_path(rel_path: str) -> bool:
    return (
        (rel_path.startswith(layout.PROPOSALS_DIR + "/") or rel_path.startswith(layout.LEGACY_PROPOSALS_DIR + "/"))
        and rel_path.endswith(".json")
        and rel_path.count("/") == 1
    )


NO_GIT = (
    "Using a Git remote requires the `git` program, which is not installed on this machine. "
    "Install Git (for example from git-scm.com), or connect a shared folder instead—folder sync "
    "needs no extra tools."
)
NO_REMOTE = (
    "This memory is not connected to a shared replica yet, so there is nothing to sync with. "
    "To share or back it up, connect it to a folder (an external drive or a Drive/iCloud folder)."
)
BUSY = "Could not sync: another agent is currently writing; please try again."
SAFE_LOCALLY = " Local changes are safely saved on this machine and will sync next time."
UNRELATED = (
    "The memory on this machine and the one in the shared replica were created independently: they "
    "share no common history and cannot be merged automatically. Nothing was merged and your local "
    "memory was left untouched. To share this memory, connect it to an empty replica."
)

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_SCP_RE = re.compile(r"^[A-Za-z0-9._~-]+@[A-Za-z0-9._-]+:")
_HOST_PATH_RE = re.compile(r"^[A-Za-z0-9._-]{2,}:")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")


@dataclass
class SyncResult:
    ok: bool
    message: str
    pushed: int = 0
    pulled: int = 0
    conflicts: List[str] = field(default_factory=list)
    proposals: List[str] = field(default_factory=list)


# --- Invoking git ---

@dataclass
class _CmdOut:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0


class _NoGitError(Exception):
    """The `git` executable is not available on this machine."""


class _GitError(Exception):
    """A `git` command exited with a non-zero status."""

    def __init__(self, result: _CmdOut) -> None:
        super().__init__(result.stderr)
        self.result = result


class _NetworkError(_GitError):
    """Could not reach or authenticate with the Git remote."""


def _has_git() -> bool:
    return shutil.which("git") is not None


def _git_env() -> Dict[str, str]:
    """Sanitized environment for `git`: strips repo-override vars and disables interactive prompts."""
    env = dict(os.environ)
    for var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    ):
        env.pop(var, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "echo"
    env["GCM_INTERACTIVE"] = "never"
    env["GIT_EDITOR"] = "true"
    env["GIT_MERGE_AUTOEDIT"] = "no"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    return env


def _run_git(cmd: List[str], cwd: Path, timeout: int) -> _CmdOut:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=_git_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except FileNotFoundError:
        if not _has_git():
            raise _NoGitError()
        return _CmdOut(127, "", "Memory folder not found.")
    except subprocess.TimeoutExpired:
        return _CmdOut(124, "", "git timed out.")
    except OSError as err:
        return _CmdOut(126, "", "Could not run git (%s)." % err.__class__.__name__)
    return _CmdOut(
        proc.returncode,
        proc.stdout.decode("utf-8", errors="replace"),
        proc.stderr.decode("utf-8", errors="replace"),
    )


class _Git:
    """Runs `git` inside a memory directory with deterministic, cross-platform options."""

    def __init__(self, memory: Path) -> None:
        self.memory = memory
        self._identity: Optional[List[str]] = None

    def __call__(
        self,
        *args: str,
        timeout: int = LOCAL_TIMEOUT,
        with_identity: bool = False,
        extra: Sequence[str] = (),
        check: bool = False,
    ) -> _CmdOut:
        cmd = [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.quotepath=false",
            "-c",
            "core.autocrlf=false",
        ]
        if with_identity:
            cmd += self.identity()
        cmd += list(extra) + list(args)
        out = _run_git(cmd, self.memory, timeout)
        if check and not out.ok:
            raise _GitError(out)
        return out

    def identity(self) -> List[str]:
        """Fallback committer name and email when none are configured on the machine."""
        if self._identity is None:
            extra: List[str] = []
            for key, val in (("user.name", "memboard"), ("user.email", "memboard@localhost")):
                if not self("config", "--get", key).stdout.strip():
                    extra += ["-c", "%s=%s" % (key, val)]
            self._identity = extra
        return self._identity


def _git_detail(out: _CmdOut) -> str:
    """Last non-empty line of git's output, passed through the secret redactor."""
    lines = [line.strip() for line in (out.stderr or out.stdout or "").splitlines() if line.strip()]
    if not lines:
        return ""
    return " (git said: '%s')" % redact(lines[-1])[0][:300]


def _host_label() -> str:
    try:
        name = socket.gethostname() or ""
    except OSError:
        name = ""
    name = " ".join(name.split(".")[0].split())[:40]
    return name or "this-machine"


def _changes_label(count: int) -> str:
    return "1 change" if count == 1 else "%d changes" % count


# --- Reading repository state ---

def _is_repo(git: _Git) -> bool:
    """True only when `memory` owns its own `.git` (an ancestor repository does not count)."""
    if not (git.memory / ".git").exists():
        return False
    out = git("rev-parse", "--show-toplevel")
    top = out.stdout.strip()
    if not out.ok or not top:
        return False
    try:
        return os.path.samefile(top, str(git.memory))
    except OSError:
        return False


def _branch(git: _Git) -> str:
    out = git("symbolic-ref", "--short", "-q", "HEAD")
    return out.stdout.strip() if out.ok else ""


def _head_commit(git: _Git, ref: str = "HEAD") -> str:
    out = git("rev-parse", "--verify", "-q", ref + "^{commit}")
    return out.stdout.strip() if out.ok else ""


def _remotes(git: _Git) -> List[str]:
    return [line.strip() for line in git("remote").stdout.splitlines() if line.strip()]


def _remote_url(git: _Git) -> str:
    out = git("config", "--get", "remote.%s.url" % REMOTE)
    return out.stdout.strip() if out.ok else ""


def _remote_extra_args(git: _Git) -> List[str]:
    """Allow local filesystem Git remotes even if owned by another user account."""
    url = _remote_url(git)
    return ["-c", "safe.directory=" + url] if url and os.path.isabs(url) else []


def _git_dir(git: _Git) -> Path:
    raw = Path(git("rev-parse", "--git-dir", check=True).stdout.strip())
    return raw if raw.is_absolute() else git.memory / raw


def _uncommitted_count(git: _Git) -> int:
    raw = git("status", "--porcelain=v1", "-z", "--untracked-files=all", check=True).stdout
    parts = raw.split("\0")
    count, idx = 0, 0
    while idx < len(parts):
        part = parts[idx]
        idx += 1
        if len(part) < 4:
            continue
        count += 1
        if part[0] in "RC" or part[1] in "RC":
            idx += 1
    return count


def _commit_count(git: _Git, since: Optional[str], until: str) -> int:
    rev_range = "%s..%s" % (since, until) if since else until
    text = git("rev-list", "--count", rev_range, check=True).stdout.strip()
    return int(text) if text.isdigit() else 0


def _change_commit_count(git: _Git, since: Optional[str], until: str) -> int:
    """Count non-merge commits excluding log-only sync bookkeeping commits."""
    rev_range = "%s..%s" % (since, until) if since else until
    raw = git("log", "--no-merges", "-z", "--format=%s", rev_range, check=True).stdout
    total = 0
    for subject in raw.split("\0"):
        cleaned = subject.strip()
        if not cleaned:
            continue
        if cleaned.startswith(LOG_COMMIT_PREFIX) or cleaned.startswith(LEGACY_LOG_COMMIT_PREFIX):
            continue
        total += 1
    return total


def _blob(git: _Git, spec: str) -> Optional[str]:
    out = git("cat-file", "blob", spec)
    return out.stdout if out.ok else None


def _conflict_stages(git: _Git) -> Dict[str, Set[int]]:
    """Unmerged files mapped to available index stages (1: base, 2: ours, 3: theirs)."""
    stages: Dict[str, Set[int]] = {}
    for record in git("ls-files", "-u", "-z", check=True).stdout.split("\0"):
        info, _, rel_path = record.partition("\t")
        parts = info.split()
        if rel_path and len(parts) >= 3 and parts[2].isdigit():
            stages.setdefault(rel_path, set()).add(int(parts[2]))
    return stages


def _unmerged_files(git: _Git) -> List[str]:
    raw = git("diff", "--name-only", "--diff-filter=U", "-z", check=True).stdout
    return [r for r in raw.split("\0") if r]


def _changed_pages(git: _Git, since: str, until: str) -> Set[str]:
    raw = git(
        "diff",
        "--name-only",
        "--no-renames",
        "-z",
        since,
        until,
        "--",
        layout.PAGES_DIR,
        layout.LEGACY_PAGES_DIR,
        check=True,
    ).stdout
    return {r for r in raw.split("\0") if _is_page_path(r)}


# --- Preparing repository files ---

def _norm_line(line: str) -> str:
    return " ".join(line.split())


def _has_lines(path: Path, lines: List[str]) -> bool:
    if not path.is_file():
        return False
    present = {_norm_line(line) for line in guard.read_text_file(path).splitlines()}
    return all(_norm_line(line) in present for line in lines)


def _ensure_lines(path: Path, lines: List[str]) -> bool:
    """Append any missing lines to `path` without removing or altering existing user entries."""
    prev = guard.read_text_file(path) if path.is_file() else ""
    present = {_norm_line(line) for line in prev.splitlines()}
    missing = [line for line in lines if _norm_line(line) not in present]
    if not missing:
        return False
    base = prev if not prev or prev.endswith("\n") else prev + "\n"
    guard.write_atomic(path, base + "\n".join(missing) + "\n")
    return True


def _prepare_repo(git: _Git) -> Optional[str]:
    if not (git.memory / ".git").exists():
        git("init", "-q", check=True)
        git("symbolic-ref", "HEAD", "refs/heads/" + BRANCH, check=True)
    if not _is_repo(git):
        return (
            "This memory contains a `.git` entry that cannot be used for syncing. "
            "Nothing was modified—inspect it before continuing."
        )
    _ensure_lines(git.memory / ".gitattributes", ATTRIBUTES)
    _ensure_lines(git.memory / ".gitignore", IGNORE)
    return None


def _commit_all(git: _Git, message: str) -> bool:
    """Stage and commit all working-tree changes; returns False when there is nothing to commit."""
    git("add", "-A", check=True)
    if _head_commit(git):
        diff = git("diff", "--cached", "--quiet")
        if diff.code == 0:
            return False
        if diff.code != 1:
            raise _GitError(diff)
    elif not git("ls-files", "-z", check=True).stdout.strip("\0"):
        return False
    git("commit", "-q", "--no-verify", "-m", message, with_identity=True, check=True)
    return True


# --- Merging changes from both sides ---

def _is_pending_proposal(text: Optional[str]) -> bool:
    try:
        raw = json.loads(text or "")
    except ValueError:
        return False
    if not isinstance(raw, dict):
        return False
    return layout.normalize_proposal_dict(raw).get("status") == proposals.PENDING


def _merge_append_only(ours: str, theirs: str) -> str:
    """Keep all lines from `ours` and append new lines from `theirs` after their shared prefix."""
    our_lines, their_lines = ours.splitlines(), theirs.splitlines()
    common = 0
    while common < min(len(our_lines), len(their_lines)) and our_lines[common] == their_lines[common]:
        common += 1
    extra = [line for line in their_lines[common:] if not (line.startswith("{") and line in our_lines)]
    return "\n".join(our_lines + extra).rstrip("\n") + "\n"


def _short_snippet(lines: List[str]) -> str:
    text = " / ".join(lines[:3])
    if not text:
        return "(no differing lines)"
    return text if len(text) <= 240 else text[:239] + "…"


def _first_differences(ours: str, theirs: str) -> Tuple[str, str]:
    our_lines, their_lines = ours.splitlines(), theirs.splitlines()
    from_ours: List[str] = []
    from_theirs: List[str] = []
    matcher = difflib.SequenceMatcher(None, our_lines, their_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        from_ours += [line.strip() for line in our_lines[i1:i2] if line.strip()]
        from_theirs += [line.strip() for line in their_lines[j1:j2] if line.strip()]
        if len(from_ours) >= 3 and len(from_theirs) >= 3:
            break
    return _short_snippet(from_ours), _short_snippet(from_theirs)


def _conflict_proposal(name: str, ours: str, theirs: str, host: str) -> Optional[dict]:
    """Build a multi-option conflict proposal for `name`, or None if only dates/authors differ."""
    page_ours, page_theirs = pg.read_text(name, ours), pg.read_text(name, theirs)
    body_differs = page_ours.body.strip() != page_theirs.body.strip()
    summary_differs = bool(
        page_ours.summary.strip()
        and page_theirs.summary.strip()
        and page_ours.summary.strip() != page_theirs.summary.strip()
    )
    if not body_differs and not summary_differs:
        return None

    def make_change(page_obj: pg.Page) -> dict:
        out: dict = {"page": name, "body": page_obj.body}
        if summary_differs:
            out["summary"] = page_obj.summary
        return out

    if body_differs:
        ours_says, theirs_says = _first_differences(page_ours.body, page_theirs.body)
    else:
        ours_says, theirs_says = "Summary: " + page_ours.summary, "Summary: " + page_theirs.summary
    title = page_ours.title
    return {
        "kind": "contradiction",
        "title": "Page '%s' changed on two machines" % title,
        "why": (
            "Modified on this machine (%s) and on another machine before syncing. "
            "This machine's version was kept for now; choose which version to keep. "
            "Neither version is lost: the other is in this proposal and in history." % host
        ),
        "pages": [name],
        "conflicts": [
            {"page": name, "says": "On this machine: " + ours_says},
            {"page": name, "says": "On the other machine: " + theirs_says},
        ],
        "options": [
            {
                "title": "Keep this machine's version",
                "note": "Version kept on %s during sync." % host,
                "changes": [make_change(page_ours)],
            },
            {
                "title": "Keep the other machine's version",
                "note": "Version received from the shared replica.",
                "changes": [make_change(page_theirs)],
            },
        ],
    }


def _complete_index(memory: Path, remote_index_text: Optional[str]) -> bool:
    """Ensure every page on disk appears in `index.md`, preserving its section from the remote index."""
    index = pg.read_index(memory)
    other = pg.read_index_text(remote_index_text) if remote_index_text else None
    added = False
    for folder in (memory / layout.LEGACY_PAGES_DIR, memory / layout.PAGES_DIR):
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.md")):
            name = path.stem
            if not path.is_file() or not pg.valid_name(name) or index.locate(name) is not None:
                continue
            page_obj = pg.read_text(name, guard.read_text_file(path))
            pg.put_in_index(index, page_obj, other.section_of(name) if other else None)
            added = True
    if added:
        guard.write_atomic(layout.index_path(memory), pg.compose_index(index))
    return added


def _save_backup_object(memory: Path, text: str, touched: List[str]) -> str:
    """Store `text` in `history/objects/` so no version is ever lost."""
    obj_id = guard.digest(text)
    obj_dir = layout.history_objects_dir(memory)
    if not (obj_dir / obj_id).exists():
        guard.store_object(memory, text)
        touched.append((obj_dir / obj_id).relative_to(memory).as_posix())
    return obj_id


def _record_merged_pages(
    memory: Path,
    rel_paths: Set[str],
    author: str,
    now: datetime,
    touched: List[str],
) -> None:
    """Record the post-merge digest of pages edited on both machines so they don't look manually edited."""
    known = guard.known_digests(memory)
    when = now.strftime("%Y-%m-%d %H:%M")
    log_rel = layout.history_log_path(memory).relative_to(memory).as_posix()
    for rel_path in sorted(rel_paths):
        name = Path(rel_path).stem
        file_path = memory / rel_path
        if not pg.valid_name(name) or not file_path.is_file():
            continue
        text = guard.read_text_file(file_path)
        if known.get(name) == guard.digest(text):
            continue
        after_id = _save_backup_object(memory, text, touched)
        if log_rel not in touched:
            touched.append(log_rel)
        guard.append_history_entry(
            memory,
            {
                "id": guard.new_id(memory, now),
                "when": when,
                "author": author,
                "action": "sync",
                "page": name,
                "title": pg.read_text(name, text).title,
                "why": "Modified on two machines; recorded merged result.",
                "before": known.get(name),
                "after": after_id,
                "undoes": None,
            },
        )


def _resolve_conflicts(
    git: _Git,
    stages: Dict[str, Set[int]],
    both_edited: Set[str],
    tracking: str,
    author: str,
    host: str,
    now: datetime,
    touched: List[str],
) -> Tuple[List[str], List[str]]:
    """Resolve every Git merge conflict without data loss, returning `(conflicts, proposal_ids)`."""
    memory = git.memory
    conflicts: List[str] = []
    to_propose: List[Tuple[str, str, str]] = []

    for rel_path in sorted(stages):
        present = stages[rel_path]
        in_both = 2 in present and 3 in present
        side = "--ours" if 2 in present else "--theirs"
        if _is_page_path(rel_path):
            if in_both:
                ours, theirs = _blob(git, ":2:" + rel_path), _blob(git, ":3:" + rel_path)
                if ours is None or theirs is None:
                    raise _GitError(_CmdOut(1, "", "Could not read %s." % rel_path))
                to_propose.append((rel_path, ours, theirs))
        elif _is_append_only(rel_path) and in_both:
            ours, theirs = _blob(git, ":2:" + rel_path), _blob(git, ":3:" + rel_path)
            if ours is None or theirs is None:
                raise _GitError(_CmdOut(1, "", "Could not read %s." % rel_path))
            guard.write_atomic(memory / rel_path, _merge_append_only(ours, theirs))
            touched.append(rel_path)
            continue
        elif _is_proposal_path(rel_path):
            if (
                in_both
                and _is_pending_proposal(_blob(git, ":2:" + rel_path))
                and not _is_pending_proposal(_blob(git, ":3:" + rel_path))
            ):
                side = "--theirs"
        elif _is_index_file(rel_path) or _is_settings_file(rel_path) or _is_history_path(rel_path):
            pass
        else:
            conflicts.append(rel_path)
        git("checkout", side, "--", rel_path, check=True)
        touched.append(rel_path)

    if stages:
        remote_idx = _blob(git, tracking + ":" + layout.INDEX_FILE)
        if remote_idx is None:
            remote_idx = _blob(git, tracking + ":" + layout.LEGACY_INDEX_FILE)
        if _complete_index(memory, remote_idx):
            touched.append(layout.index_path(memory).relative_to(memory).as_posix())

    _record_merged_pages(memory, both_edited | {r for r, _, _ in to_propose}, author, now, touched)

    proposal_ids: List[str] = []
    prop_dir_rel = layout.proposals_dir(memory).relative_to(memory).as_posix()
    for rel_path, ours, theirs in to_propose:
        _save_backup_object(memory, theirs, touched)
        prop_dict = _conflict_proposal(Path(rel_path).stem, ours, theirs, host)
        if prop_dict is None:
            continue
        conflicts.append(rel_path)
        received = proposals.receive(memory, [prop_dict], author, now=now)
        for prop in received.saved:
            touched.append("%s/%s.json" % (prop_dir_rel, prop.id))
            proposal_ids.append(prop.id)
    return conflicts, proposal_ids


def _abort_merge(git: _Git, touched: List[str]) -> None:
    """Restore the working tree to its exact pre-merge state."""
    if not git("merge", "--abort").ok:
        git("reset", "-q", "--merge")
    for rel_path in reversed(list(dict.fromkeys(touched))):
        if git("cat-file", "-e", "HEAD:" + rel_path).ok:
            git("checkout", "-q", "HEAD", "--", rel_path)
        else:
            try:
                (git.memory / rel_path).unlink()
            except OSError:
                pass


def _merge_tracking(
    git: _Git,
    tracking: str,
    author: str,
    host: str,
    now: datetime,
) -> Union[SyncResult, Tuple[List[str], List[str]]]:
    before = _head_commit(git)
    base = git("merge-base", "HEAD", tracking, check=True).stdout.strip()
    both_edited = _changed_pages(git, base, before) & _changed_pages(git, base, tracking)
    out = git(
        "merge",
        "--no-ff",
        "--no-commit",
        "-q",
        tracking,
        with_identity=True,
        extra=["-c", "merge.renames=false"],
    )
    touched: List[str] = []
    try:
        stages = _conflict_stages(git)
        if not out.ok and not stages:
            raise _GitError(out)
        conflicts, proposal_ids = _resolve_conflicts(
            git, stages, both_edited, tracking, author, host, now, touched
        )
        git("add", "-A", check=True)
        if _unmerged_files(git):
            raise _GitError(_CmdOut(1, "", "Unresolved merge files remained."))
        git(
            "commit",
            "-q",
            "--no-verify",
            "-m",
            "Merge shared replica on %s (%s)" % (host, author),
            with_identity=True,
            check=True,
        )
    except (_GitError, OSError, ValueError) as err:
        _abort_merge(git, touched)
        detail = _git_detail(err.result) if isinstance(err, _GitError) else ""
        return SyncResult(
            False,
            "Could not merge changes from the shared replica with this machine. Nothing was changed."
            + SAFE_LOCALLY
            + detail,
        )
    return conflicts, proposal_ids


# --- Talking to the remote ---

def _remote_head(git: _Git, branch: str, extra: List[str]) -> str:
    out = git("ls-remote", "--heads", REMOTE, "refs/heads/" + branch, timeout=NETWORK_TIMEOUT, extra=extra)
    if not out.ok:
        raise _NetworkError(out)
    for line in out.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref.strip() == "refs/heads/" + branch:
            return sha.strip()
    return ""


def _push_branch(git: _Git, branch: str, extra: List[str]) -> _CmdOut:
    ref = "refs/heads/" + branch
    return git("push", "-q", "--no-verify", REMOTE, "%s:%s" % (ref, ref), timeout=NETWORK_TIMEOUT, extra=extra)


def _format_sync_message(
    pushed: int,
    pulled: int,
    conflicts: List[str],
    proposal_ids: List[str],
    other_where: str = "remains in the shared replica",
) -> str:
    parts = []
    if pushed:
        parts.append("pushed %s to the shared replica" % _changes_label(pushed))
    if pulled:
        parts.append(
            "pulled %s from %s" % (_changes_label(pulled), "it" if pushed else "the shared replica")
        )
    text = ("Done: " + " and ".join(parts) + ".") if parts else "Done: already up to date with the shared replica."
    pages = [Path(c).stem for c in conflicts if _is_page_path(c)]
    others = [c for c in conflicts if not _is_page_path(c)]
    if pages:
        quoted = ", ".join("'%s'" % p for p in pages)
        if len(pages) == 1:
            text += " Page %s changed on both machines: kept this machine's version" % quoted
        else:
            text += " Pages %s changed on both machines: kept this machine's versions" % quoted
        if proposal_ids:
            text += " and queued %s so you can choose which to keep." % (
                "a proposal" if len(proposal_ids) == 1 else "proposals"
            )
        else:
            text += "; the other version is preserved in history."
    if others:
        text += (
            " Also modified on both sides: %s (kept this machine's version; the other %s)."
            % (", ".join(others), other_where)
        )
    return text


def _sync_git(memory: Path, author: str, now: datetime) -> SyncResult:
    git = _Git(memory)
    err = _prepare_repo(git)
    if err:
        return SyncResult(False, err)
    branch = _branch(git)
    if not branch:
        return SyncResult(
            False,
            "This memory is on a detached Git commit rather than its main branch. "
            "Nothing was changed—inspect it before syncing.",
        )
    host = _host_label()
    _commit_all(git, "Sync from %s (%s)" % (host, author))
    if not _head_commit(git):
        return SyncResult(True, "Nothing to sync yet: the memory is empty.")
    if REMOTE not in _remotes(git) or not _remote_url(git):
        return SyncResult(
            True,
            "Saved locally on this machine only: this memory is not connected to a shared replica. "
            "To share it with another machine, connect it to a folder (on a drive or cloud folder) "
            "or a Git remote URL and sync again.",
        )

    net_extra = _remote_extra_args(git)
    local_ref = "refs/heads/" + branch
    tracking_ref = "refs/remotes/%s/%s" % (REMOTE, branch)
    pushed = pulled = 0
    conflicts: List[str] = []
    proposal_ids: List[str] = []
    for attempt in range(2):
        remote_sha = _remote_head(git, branch, net_extra)
        if not remote_sha:
            pushed = _change_commit_count(git, None, "HEAD")
            out = _push_branch(git, branch, net_extra)
            if out.ok:
                break
            if attempt == 0 and _remote_head(git, branch, net_extra):
                continue
            raise _NetworkError(out)

        out = git(
            "fetch",
            "-q",
            "--no-tags",
            REMOTE,
            "+%s:%s" % (local_ref, tracking_ref),
            timeout=NETWORK_TIMEOUT,
            extra=net_extra,
        )
        if not out.ok:
            raise _NetworkError(out)
        behind = _commit_count(git, "HEAD", tracking_ref)
        ahead = _commit_count(git, tracking_ref, "HEAD")
        if behind:
            common = git("merge-base", "HEAD", tracking_ref)
            if common.code == 1:
                return SyncResult(False, UNRELATED)
            if not common.ok:
                raise _GitError(common)
            incoming = _change_commit_count(git, "HEAD", tracking_ref)
            if ahead:
                merged = _merge_tracking(git, tracking_ref, author, host, now)
                if isinstance(merged, SyncResult):
                    merged.pulled, merged.conflicts, merged.proposals = pulled, conflicts, proposal_ids
                    return merged
                conflicts += merged[0]
                proposal_ids += merged[1]
            else:
                ff = git("merge", "--ff-only", "-q", tracking_ref)
                if not ff.ok:
                    return SyncResult(
                        False,
                        "Could not pull changes from the shared replica. Nothing was changed."
                        + SAFE_LOCALLY
                        + _git_detail(ff),
                        pulled=pulled,
                        conflicts=conflicts,
                        proposals=proposal_ids,
                    )
            pulled += incoming
        if not ahead:
            pushed = 0
            break
        pushed = _change_commit_count(git, tracking_ref, "HEAD")
        out = _push_branch(git, branch, net_extra)
        if out.ok:
            break
        if attempt == 0 and _remote_head(git, branch, net_extra) != remote_sha:
            continue
        raise _NetworkError(out)
    else:
        return SyncResult(
            False,
            "The shared replica changed concurrently during sync and local changes could not be pushed yet. "
            "Please try again." + SAFE_LOCALLY,
            pulled=pulled,
            conflicts=conflicts,
            proposals=proposal_ids,
        )

    guard.write_atomic(_git_dir(git) / SYNCED_MARKER, now.strftime("%Y-%m-%d %H:%M") + "\n")
    notice = ""
    if pulled or conflicts or proposal_ids:
        try:
            guard.write_log_entry(
                memory,
                now,
                "sync",
                "Sync",
                "By %s. Pushed %d and pulled %s." % (author, pushed, _changes_label(pulled)),
            )
            if _commit_all(git, "%s (%s, %s)" % (LOG_COMMIT_PREFIX, host, author)) and not _push_branch(
                git, branch, net_extra
            ).ok:
                notice = " The log entry will sync next time."
        except (_GitError, OSError):
            notice = " The log entry will be saved on the next sync."
    return SyncResult(
        True,
        _format_sync_message(pushed, pulled, conflicts, proposal_ids) + notice,
        pushed=pushed,
        pulled=pulled,
        conflicts=conflicts,
        proposals=proposal_ids,
    )


# --- Public API ---

def status(memory: Path) -> dict:
    """Inspect local sync state without contacting any remote server.

    Returns exact keys matching `view.data()['sync']`:
    `{"has_git", "is_repo", "remote", "uncommitted", "ahead", "behind", "last_sync", "ready", "kind", "reachable"}`.
    """
    memory = Path(memory)
    data = {
        "has_git": _has_git(),
        "is_repo": False,
        "remote": "",
        "uncommitted": 0,
        "ahead": 0,
        "behind": 0,
        "last_sync": "",
        "ready": False,
        "kind": "",
        "reachable": True,
    }
    from . import folder_sync

    if folder_sync.target_of(memory) is not None:
        st = folder_sync.status(memory)
        data.update(
            kind="folder",
            ready=True,
            remote=str(st.get("remote") or ""),
            reachable=bool(st.get("reachable")),
            last_sync=str(st.get("last_sync") or ""),
            ahead=int(st.get("ahead") or 0),
            behind=int(st.get("behind") or 0),
        )
        return data
    if not data["has_git"] or not memory.is_dir():
        return data
    git = _Git(memory)
    try:
        if not _is_repo(git):
            return data
        data["is_repo"] = True
        data["ready"] = _has_lines(memory / ".gitattributes", ATTRIBUTES) and _has_lines(
            memory / ".gitignore", IGNORE
        )
        data["remote"] = _remote_url(git) if REMOTE in _remotes(git) else ""
        data["kind"] = "git" if data["remote"] else ""
        branch = _branch(git)
        data["uncommitted"] = _uncommitted_count(git)
        if branch and _head_commit(git):
            tracking = "refs/remotes/%s/%s" % (REMOTE, branch)
            if _head_commit(git, tracking):
                data["ahead"] = _commit_count(git, tracking, "HEAD")
                data["behind"] = _commit_count(git, "HEAD", tracking)
            elif data["remote"]:
                data["ahead"] = _commit_count(git, None, "HEAD")
        git_folder = _git_dir(git)
        for marker_name in (SYNCED_MARKER, LEGACY_SYNCED_MARKER):
            marker = git_folder / marker_name
            if marker.is_file():
                data["last_sync"] = guard.read_text_file(marker).strip()
                break
    except _NoGitError:
        data["has_git"] = False
    except _GitError:
        pass
    return data


def prepare(memory: Path) -> SyncResult:
    """Initialize `memory` as a Git repo if needed and ensure `.gitattributes` and `.gitignore` entries."""
    memory = Path(memory)
    err = guard.check_memory(memory)
    if err:
        return SyncResult(False, err)
    if not _has_git():
        return SyncResult(False, NO_GIT)
    try:
        with guard.lock(memory):
            err = _prepare_repo(_Git(memory))
    except guard.BusyError:
        return SyncResult(False, BUSY)
    except _NoGitError:
        return SyncResult(False, NO_GIT)
    except _GitError as git_err:
        return SyncResult(False, "Could not prepare the memory for Git sync." + _git_detail(git_err.result))
    if err:
        return SyncResult(False, err)
    return SyncResult(True, "Memory is ready for syncing.")


def _is_bare_git_replica(path: Path) -> bool:
    """True when `path` is already a bare Git repository (uses Git sync rather than plain folder sync)."""
    return (path / "HEAD").is_file() and (path / "objects").is_dir()


def _remove_git_remote(memory: Path) -> None:
    """Drop the `memboard` Git remote when switching to plain folder sync without deleting history."""
    if not _has_git() or not (memory / ".git").exists():
        return
    git = _Git(memory)
    try:
        if _is_repo(git) and REMOTE in _remotes(git):
            git("remote", "remove", REMOTE)
    except (_NoGitError, _GitError, OSError):
        pass


def _is_local_folder_target(target: str) -> bool:
    """True when `target` denotes a local/mounted directory path rather than a Git URL."""
    if _WIN_DRIVE_RE.match(target) or target.startswith("\\\\"):
        return True
    if _SCHEME_RE.match(target) or _SCP_RE.match(target):
        return False
    if _HOST_PATH_RE.match(target) and not target.startswith(("/", "~", ".")):
        return False
    return True


def _prepare_bare_folder(git: _Git, path: Path) -> Optional[str]:
    try:
        own = git.memory.resolve()
        dest = path.resolve()
        inside = dest == own or own in dest.parents
    except OSError:
        inside = False
    if inside:
        return "The shared replica cannot be inside the memory folder: choose a folder outside it."
    if path.exists() and not path.is_dir():
        return "'%s' is a file, not a folder: choose an empty folder." % path
    empty = not path.exists() or not [p for p in path.iterdir() if p.name != ".DS_Store"]
    if empty:
        path.mkdir(parents=True, exist_ok=True)
        git("init", "--bare", "-q", str(path), check=True)
        git("--git-dir=" + str(path), "symbolic-ref", "HEAD", "refs/heads/" + BRANCH, check=True)
        return None
    out = git(
        "--git-dir=" + str(path),
        "rev-parse",
        "--is-bare-repository",
        extra=["-c", "safe.directory=" + str(path)],
    )
    if out.ok and out.stdout.strip() == "true":
        return None
    return (
        "Folder '%s' already has other files and is not a shared replica: choose an empty folder "
        "or an existing replica of this memory." % path
    )


def _connect_git(memory: Path, target: str) -> SyncResult:
    git = _Git(memory)
    err = _prepare_repo(git)
    if err:
        return SyncResult(False, err)
    dest = target
    if _is_local_folder_target(target):
        path = Path(os.path.abspath(os.path.expanduser(target)))
        err = _prepare_bare_folder(git, path)
        if err:
            return SyncResult(False, err)
        dest = str(path)
    if REMOTE in _remotes(git):
        git("remote", "set-url", REMOTE, dest, check=True)
    else:
        git("remote", "add", REMOTE, dest, check=True)
    return SyncResult(
        True,
        "Connected shared replica at %s. Nothing has been pushed or pulled yet—run sync to exchange changes."
        % redact(dest)[0],
    )


def connect(memory: Path, target: str) -> SyncResult:
    """Connect `memory` to `target` (a plain shared folder or a Git remote URL) without syncing yet."""
    memory = Path(memory)
    err = guard.check_memory(memory)
    if err:
        return SyncResult(False, err)
    target = (target or "").strip()
    if not target:
        return SyncResult(False, "Missing shared replica target: provide a folder path or a Git remote URL.")
    if target.startswith("-"):
        return SyncResult(False, "Invalid target '%s': cannot start with a hyphen." % redact(target)[0])
    if any(ch in target for ch in "\n\r\0"):
        return SyncResult(False, "Invalid target: must be a single line.")
    from . import folder_sync

    if _is_local_folder_target(target):
        path = Path(os.path.abspath(os.path.expanduser(target)))
        if not _is_bare_git_replica(path):
            res = folder_sync.connect(memory, path)
            if res.ok:
                _remove_git_remote(memory)
            return res
    if not _has_git():
        return SyncResult(False, NO_GIT)
    try:
        with guard.lock(memory):
            res = _connect_git(memory, target)
        if res.ok and folder_sync.target_of(memory) is not None:
            folder_sync.disconnect(memory)
        return res
    except guard.BusyError:
        return SyncResult(False, BUSY)
    except _NoGitError:
        return SyncResult(False, NO_GIT)
    except _GitError as git_err:
        return SyncResult(False, "Could not connect shared replica." + _git_detail(git_err.result))
    except OSError as os_err:
        return SyncResult(False, "Could not prepare shared replica folder (%s)." % os_err.__class__.__name__)


def disconnect(memory: Path) -> SyncResult:
    """Disconnect `memory` from its shared replica without deleting any local or remote files."""
    memory = Path(memory)
    err = guard.check_memory(memory)
    if err:
        return SyncResult(False, err)
    from . import folder_sync

    if folder_sync.target_of(memory) is not None:
        return folder_sync.disconnect(memory)
    if not _has_git():
        return SyncResult(True, "This memory was not connected to any shared replica.")
    git = _Git(memory)
    try:
        with guard.lock(memory):
            if not _is_repo(git) or REMOTE not in _remotes(git):
                return SyncResult(True, "This memory was not connected to any shared replica.")
            git("remote", "remove", REMOTE, check=True)
    except guard.BusyError:
        return SyncResult(False, BUSY)
    except _NoGitError:
        return SyncResult(False, NO_GIT)
    except _GitError as git_err:
        return SyncResult(False, "Could not disconnect shared replica." + _git_detail(git_err.result))
    return SyncResult(
        True,
        "Disconnected: this memory is no longer shared. Local and replica files were left untouched.",
    )


def sync(memory: Path, author: str, now: Optional[datetime] = None) -> SyncResult:
    """Two-way sync between `memory` and its connected shared folder or Git remote."""
    memory = Path(memory)
    now = now or datetime.now()
    err = guard.check_memory(memory) or guard.check_author_slug(author)
    if err:
        return SyncResult(False, err)
    from . import folder_sync

    if folder_sync.target_of(memory) is not None:
        return folder_sync.sync_folder(memory, author, now)
    if not _has_git():
        return SyncResult(True, NO_REMOTE)
    try:
        with guard.lock(memory):
            return _sync_git(memory, author, now)
    except guard.BusyError:
        return SyncResult(False, BUSY)
    except _NoGitError:
        return SyncResult(False, NO_GIT)
    except _NetworkError as net_err:
        return SyncResult(
            False,
            "Could not reach the shared replica: check that the drive or shared folder is mounted, "
            "or that your network and credentials are available."
            + SAFE_LOCALLY
            + _git_detail(net_err.result),
        )
    except _GitError as git_err:
        return SyncResult(
            False,
            "Could not sync: failed while saving changes locally." + _git_detail(git_err.result),
        )
