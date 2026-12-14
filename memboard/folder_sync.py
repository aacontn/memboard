"""Git-free shared folder sync: an external drive, Google Drive, iCloud, Dropbox, or network share.

The replica folder holds plain memory files and merges bidirectionally with the local memory without
losing data. Local sync state (last synced file digests) is stored per machine in `.local/sync.json`
(or legacy `.equipo/copia.json`) and never travels with the replica.

Safety invariants:
- Never deletes a file except a page whose undo/removal is recorded in history (and its content is
  preserved in `history/objects/`).
- Never overwrites a version without archiving it in `history/objects/` first.
- Never follows symlinks or writes outside the memory and replica directories.
- Refuses to merge two unrelated memories created independently.
- When a page changed on both machines, keeps this machine's version and queues a proposal with both
  options so the owner can choose.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from . import guard, layout, paths, proposals, sync
from . import page as pg

MARKER = layout.SHARED_REPLICA_MARKER
LEGACY_MARKER = layout.LEGACY_SHARED_REPLICA_MARKER
FORMAT = 1
ABOUT = "Shared replica of a Memboard memory. Do not edit directly here—edit your memory and sync."
TMP_SUFFIX = ".memboard-tmp"
OS_JUNK = ("desktop.ini", "Thumbs.db")

NOT_CONNECTED = (
    "This memory is not connected to a shared folder. To share it with another machine, "
    "connect it to a folder (on a drive or cloud folder) and sync again."
)
DOWNLOADING = (
    "The shared folder is still downloading on this machine: some cloud placeholder files have not "
    "finished downloading yet. Nothing was synced; try again once the download completes."
)

SyncResult = sync.SyncResult


# --- Enumerating syncable files ---

def _should_skip(name: str) -> bool:
    return name.startswith(".") or name.endswith(TMP_SUFFIX) or name in OS_JUNK


def _valid_rel_path(rel_path: str) -> bool:
    """True for clean POSIX-style relative paths without `..`, empty segments, or hidden segments."""
    if not rel_path or "\0" in rel_path or rel_path.startswith("/") or "\\" in rel_path:
        return False
    return all(part and part not in (".", "..") and not part.startswith(".") for part in rel_path.split("/"))


def _raise_walk_error(err: OSError) -> None:
    raise err


def _files(folder: Path) -> Dict[str, Path]:
    """Return regular syncable files mapped by `/` relative path, skipping dotfiles, markers, and symlinks."""
    out: Dict[str, Path] = {}
    root = str(folder)
    if not os.path.isdir(root):
        return out
    for current, dirs, names in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        dirs[:] = sorted(
            d
            for d in dirs
            if not d.startswith(".") and not os.path.islink(os.path.join(current, d))
        )
        rel_dir = os.path.relpath(current, root)
        parts = [] if rel_dir == os.curdir else rel_dir.split(os.sep)
        for name in names:
            if _should_skip(name) or (not parts and name in (MARKER, LEGACY_MARKER)):
                continue
            full = os.path.join(current, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel_path = "/".join(parts + [name])
            if _valid_rel_path(rel_path):
                out[rel_path] = Path(full)
    return out


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digests(file_map: Dict[str, Path]) -> Dict[str, str]:
    return {rel: _sha256(path.read_bytes()) for rel, path in file_map.items()}


def _is_cloud_downloading(folder: Path) -> bool:
    """True if `folder` contains an undownloaded iCloud placeholder file (`.name.icloud`)."""
    for _, dirs, names in os.walk(str(folder), followlinks=False):
        if any(n.startswith(".") and n.endswith(".icloud") for n in list(names) + list(dirs)):
            return True
        dirs[:] = [d for d in dirs if not d.startswith(".")]
    return False


def _count_meaningful(rel_paths: List[str]) -> int:
    """Count meaningful file changes excluding accompanying log, index, and history files."""
    rel_paths = list(dict.fromkeys(rel_paths))
    count = sum(
        1
        for r in rel_paths
        if not sync._is_history_path(r) and not sync._is_log_file(r) and not sync._is_index_file(r)
    )
    return count if count or not rel_paths else 1


def _page_slug(rel_path: str) -> Optional[str]:
    """Return page slug if `rel_path` is `pages/<slug>.md` or `paginas/<slug>.md` with a valid slug."""
    for prefix in (layout.PAGES_DIR + "/", layout.LEGACY_PAGES_DIR + "/"):
        if rel_path.startswith(prefix) and rel_path.endswith(".md") and rel_path.count("/") == 1:
            name = rel_path[len(prefix):-len(".md")]
            if pg.valid_name(name):
                return name
    return None


def _is_proposal_file(rel_path: str) -> bool:
    return sync._is_proposal_path(rel_path)


# --- Atomic file writes & safe removals ---

def _real_path(root: Path, rel_path: str) -> Path:
    return root.joinpath(*rel_path.split("/"))


def _ensure_no_symlinks(root: Path, rel_path: str) -> None:
    parts = rel_path.split("/")
    for idx in range(1, len(parts)):
        if root.joinpath(*parts[:idx]).is_symlink():
            raise OSError("Symlink encountered along path %s." % rel_path)


def _write_bytes_atomic(root: Path, rel_path: str, data: bytes) -> None:
    if not _valid_rel_path(rel_path):
        raise OSError("Invalid relative path %s." % rel_path)
    _ensure_no_symlinks(root, rel_path)
    dest = _real_path(root, rel_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + TMP_SUFFIX)
    try:
        tmp.write_bytes(data)
        os.replace(str(tmp), str(dest))
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _upload_file(folder: Path, rel_path: str, data: bytes) -> None:
    _write_bytes_atomic(folder, rel_path, data)


def _download_file(memory: Path, rel_path: str, data: bytes) -> None:
    _write_bytes_atomic(memory, rel_path, data)


def _unchanged_on_replica(folder: Path, rel_path: str, expected_digest: Optional[str]) -> bool:
    """Verify the replica file has not been modified concurrently since sync started."""
    target = _real_path(folder, rel_path)
    try:
        if target.is_symlink():
            return False
        if not target.exists():
            return expected_digest is None
        return target.is_file() and _sha256(target.read_bytes()) == expected_digest
    except OSError:
        return False


def _side_by_side_name(rel_path: str, file_digest: str) -> str:
    """Filename for saving another machine's conflicting binary file alongside ours."""
    parent, _, name = rel_path.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if not stem:
        stem, dot, ext = name, "", ""
    renamed = "%s.other-machine-%s%s%s" % (stem, file_digest[:8], dot, ext)
    return (parent + "/" + renamed) if parent else renamed


def _archive_local_text(memory: Path, path: Path, touched: List[str]) -> None:
    try:
        sync._save_backup_object(memory, path.read_bytes().decode("utf-8"), touched)
    except UnicodeDecodeError:
        pass


def _delete_from_replica(folder: Path, rel_path: str, expected_digest: Optional[str]) -> bool:
    if not _valid_rel_path(rel_path):
        return False
    _ensure_no_symlinks(folder, rel_path)
    target = _real_path(folder, rel_path)
    if target.is_symlink() or not target.is_file():
        return False
    if expected_digest is not None and _sha256(target.read_bytes()) != expected_digest:
        return False
    target.unlink()
    return True


# --- Per-machine sync state (`.local/sync.json` or legacy `.equipo/copia.json`) ---

def _empty_state() -> dict:
    return {"target": None, "last_sync": "", "base": {}}


def _read_state(memory: Path) -> dict:
    try:
        raw = json.loads(layout.local_sync_path(Path(memory)).read_bytes().decode("utf-8"))
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()
    target = raw.get("target") if "target" in raw else raw.get("destino")
    if not isinstance(target, str) or not target.strip() or not os.path.isabs(target):
        return _empty_state()
    last_sync = raw.get("last_sync") if "last_sync" in raw else raw.get("ultima")
    base = raw.get("base")
    return {
        "target": target,
        "last_sync": last_sync if isinstance(last_sync, str) else "",
        "base": {
            r: h
            for r, h in base.items()
            if isinstance(r, str) and isinstance(h, str) and _valid_rel_path(r)
        }
        if isinstance(base, dict)
        else {},
    }


def _save_state(memory: Path, target: Optional[str], last_sync: str, base: Dict[str, str]) -> None:
    state_path = layout.local_sync_path(Path(memory))
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "target": target,
        "last_sync": last_sync,
        "base": dict(sorted(base.items())),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=1) + "\n"
    guard.write_atomic(state_path, text)


# --- Merging append-only files ---

def _blocks(text: str) -> List[str]:
    return [b.strip("\n") for b in re.split(r"\n[ \t]*\n", text) if b.strip()]


def _units(rel_path: str, text: str) -> List[str]:
    if rel_path.endswith(".jsonl"):
        return [line for line in text.splitlines() if line.strip()]
    return _blocks(text)


def _merge_append_file(rel_path: str, ours: str, theirs: str) -> str:
    """Merge append-only files idempotently so repeated syncs converge to identical bytes."""
    our_units, their_units = _units(rel_path, ours), _units(rel_path, theirs)
    if set(our_units) <= set(their_units):
        return theirs
    if rel_path.endswith(".jsonl"):
        return sync._merge_append_only(ours, theirs)
    seen = set(our_units)
    extra: List[str] = []
    for block in their_units:
        if block not in seen:
            extra.append(block)
            seen.add(block)
    if not extra:
        return ours
    return ours.rstrip("\n") + "\n\n" + "\n\n".join(extra) + "\n"


# --- Diffing local, replica, and base ---

def _compare(
    here: Dict[str, str],
    there: Dict[str, str],
    base: Dict[str, str],
    removed_pages: Set[str] = frozenset(),
) -> Tuple[List[str], List[str]]:
    """Compute `(to_push, to_pull)` without touching disk."""
    to_push: List[str] = []
    to_pull: List[str] = []
    for rel_path in sorted(set(here) | set(there)):
        loc, rem, bas = here.get(rel_path), there.get(rel_path), base.get(rel_path)
        if loc == rem:
            continue
        was_removed = _page_slug(rel_path) in removed_pages and bas is not None
        if rem is None:
            (to_pull if was_removed and loc == bas else to_push).append(rel_path)
        elif loc is None:
            (to_push if was_removed and rem == bas else to_pull).append(rel_path)
        elif rem == bas:
            to_push.append(rel_path)
        elif loc == bas:
            to_pull.append(rel_path)
        else:
            to_push.append(rel_path)
            to_pull.append(rel_path)
    return to_push, [r for r in to_pull if not sync._is_log_file(r)]


def _removed_pages(folder: Path) -> Set[str]:
    try:
        return {name for name, after in guard.known_digests(folder).items() if after is None}
    except (OSError, ValueError):
        return set()


def _first_line(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    for line in guard.read_text_file(path).splitlines():
        if line.strip():
            return line.strip()
    return None


def _history_log_in(file_map: Dict[str, Path]) -> Optional[Path]:
    return file_map.get("history/log.jsonl") or file_map.get("historial/registro.jsonl")


def _same_memory(
    here_files: Dict[str, Path],
    there_files: Dict[str, Path],
    here: Dict[str, str],
    there: Dict[str, str],
) -> bool:
    if all(here.get(rel) == digest for rel, digest in there.items()):
        return True
    first = _first_line(_history_log_in(here_files))
    return first is not None and first == _first_line(_history_log_in(there_files))


def _prune_removed_from_index(memory: Path, removed_names: Set[str]) -> bool:
    index = pg.read_index(memory)
    known = guard.known_digests(memory)
    to_remove = set(removed_names) | {n for n in index.names() if n in known and known[n] is None}
    changed = False
    for name in sorted(to_remove):
        exists_en = (memory / layout.PAGES_DIR / (name + ".md")).is_file()
        exists_es = (memory / layout.LEGACY_PAGES_DIR / (name + ".md")).is_file()
        if not exists_en and not exists_es:
            changed = pg.remove_from_index(index, name) or changed
    if changed:
        guard.write_atomic(layout.index_path(memory), pg.compose_index(index))
    return changed


def _unrelated_message(folder: Path) -> str:
    return (
        "The memory on this machine and the one in the shared folder (%s) were created independently: "
        "they share no common history and cannot be merged automatically. Nothing was merged and both "
        "were left untouched. To bring that shared folder's memory onto this machine, run "
        "`memboard install --from %s` into a new folder; to share this memory, connect it to an empty folder."
        % (folder, folder)
    )


# --- Two-way sync execution ---

def _run_sync(memory: Path, author: str, now: datetime) -> SyncResult:
    saved = _read_state(memory)
    if saved["target"] is None:
        return SyncResult(True, NOT_CONNECTED)
    folder = Path(saved["target"])

    # 1. Verify replica folder is mounted/reachable (never auto-create if unmounted).
    if not is_replica(folder):
        return SyncResult(
            False,
            "Could not reach the shared folder (%s): check that the drive or cloud folder is mounted."
            % folder
            + sync.SAFE_LOCALLY,
        )
    if _is_cloud_downloading(folder):
        return SyncResult(False, DOWNLOADING)

    # 2. Snapshot current file digests on both sides.
    base: Dict[str, str] = saved["base"]
    here_files, there_files = _files(memory), _files(folder)
    here, there = _digests(here_files), _digests(there_files)

    # 3. Verify both sides belong to the same memory lineage.
    if not base and there and here != there and not _same_memory(here_files, there_files, here, there):
        return SyncResult(False, _unrelated_message(folder))

    host = sync._host_label()
    touched: List[str] = []
    pulled_paths: List[str] = []
    to_delete_remote: List[str] = []
    conflicts: List[str] = []
    proposal_ids: List[str] = []
    both_edited: Set[str] = set()
    removed_here: Set[str] = set()
    side_by_side: List[Tuple[str, str]] = []

    # 4. Merge append-only files first so combined history tells us which pages were intentionally removed.
    for rel_path in sorted(set(here) | set(there)):
        if not sync._is_append_only(rel_path):
            continue
        loc, rem = here.get(rel_path), there.get(rel_path)
        if loc == rem or rem is None:
            continue
        if loc is None:
            _download_file(memory, rel_path, there_files[rel_path].read_bytes())
            if not sync._is_log_file(rel_path):
                pulled_paths.append(rel_path)
            continue
        ours_txt = guard.read_text_file(here_files[rel_path])
        theirs_txt = guard.read_text_file(there_files[rel_path])
        merged = _merge_append_file(rel_path, ours_txt, theirs_txt)
        if merged == ours_txt:
            continue
        _download_file(memory, rel_path, merged.encode("utf-8"))
        arrived = set(_units(rel_path, merged)) - set(_units(rel_path, ours_txt))
        if arrived and not sync._is_log_file(rel_path):
            pulled_paths.append(rel_path)

    # 5. Determine pages intentionally removed according to merged history.
    known = guard.known_digests(memory)

    # 6. Merge all remaining files.
    for rel_path in sorted(set(here) | set(there)):
        if sync._is_append_only(rel_path):
            continue
        loc, rem, bas = here.get(rel_path), there.get(rel_path), base.get(rel_path)
        if loc == rem:
            continue
        slug = _page_slug(rel_path)
        was_removed = slug is not None and slug in known and known[slug] is None

        if rem is None:
            if was_removed and loc == bas and slug is not None:
                guard.store_object(memory, guard.read_text_file(here_files[rel_path]))
                here_files[rel_path].unlink()
                removed_here.add(slug)
                pulled_paths.append(rel_path)
            continue

        if loc is None:
            if was_removed and rem == bas:
                sync._save_backup_object(memory, guard.read_text_file(there_files[rel_path]), touched)
                to_delete_remote.append(rel_path)
            else:
                _download_file(memory, rel_path, there_files[rel_path].read_bytes())
                pulled_paths.append(rel_path)
            continue

        if rem == bas:
            continue
        if loc == bas:
            if slug is not None:
                _archive_local_text(memory, here_files[rel_path], touched)
            _download_file(memory, rel_path, there_files[rel_path].read_bytes())
            pulled_paths.append(rel_path)
            continue

        # Modified on both machines.
        remote_bytes = there_files[rel_path].read_bytes()
        if slug is not None:
            ours_txt = guard.read_text_file(here_files[rel_path])
            theirs_txt = remote_bytes.decode("utf-8", errors="replace")
            sync._save_backup_object(memory, theirs_txt, touched)
            both_edited.add(rel_path)
            prop_dict = sync._conflict_proposal(slug, ours_txt, theirs_txt, host)
            if prop_dict is not None:
                received = proposals.receive(memory, [prop_dict], author, now=now)
                proposal_ids += [p.id for p in received.saved]
                conflicts.append(rel_path)
        elif _is_proposal_file(rel_path):
            ours_txt = guard.read_text_file(here_files[rel_path])
            theirs_txt = remote_bytes.decode("utf-8", errors="replace")
            if sync._is_pending_proposal(ours_txt) and not sync._is_pending_proposal(theirs_txt):
                sync._save_backup_object(memory, ours_txt, touched)
                _download_file(memory, rel_path, remote_bytes)
                pulled_paths.append(rel_path)
            else:
                sync._save_backup_object(memory, theirs_txt, touched)
        else:
            try:
                sync._save_backup_object(memory, remote_bytes.decode("utf-8"), touched)
            except UnicodeDecodeError:
                alt = _side_by_side_name(rel_path, _sha256(remote_bytes))
                if not _real_path(memory, alt).exists():
                    _download_file(memory, alt, remote_bytes)
                side_by_side.append((rel_path, alt))
                continue
            if (
                not sync._is_index_file(rel_path)
                and not sync._is_settings_file(rel_path)
                and not sync._is_history_path(rel_path)
            ):
                conflicts.append(rel_path)

    # 7. Update index and history for newly arrived or merged pages.
    _prune_removed_from_index(memory, removed_here)
    if pulled_paths or conflicts or both_edited:
        remote_idx_path = there_files.get(layout.INDEX_FILE) or there_files.get(layout.LEGACY_INDEX_FILE)
        remote_idx_text = guard.read_text_file(remote_idx_path) if remote_idx_path is not None else None
        sync._complete_index(memory, remote_idx_text)
        sync._record_merged_pages(memory, both_edited, author, now, touched)

    # 8. Append log entry before uploading so it travels to the replica in this same pass.
    now_here = _digests(_files(memory))
    pushed_count = _count_meaningful([r for r, h in now_here.items() if there.get(r) != h] + to_delete_remote)
    pulled_count = _count_meaningful(pulled_paths)
    if pulled_paths or conflicts or proposal_ids:
        guard.write_log_entry(
            memory,
            now,
            "sync",
            "Sync",
            "By %s. Pushed %d and pulled %s." % (author, pushed_count, sync._changes_label(pulled_count)),
        )

    # 9. Upload local files differing from the replica, checking against concurrent edits on the replica.
    final_files = _files(memory)
    final_base: Dict[str, str] = {}
    concurrent_changes: List[str] = []
    for rel_path in sorted(final_files):
        data = final_files[rel_path].read_bytes()
        digest = _sha256(data)
        if there.get(rel_path) != digest:
            if not _unchanged_on_replica(folder, rel_path, there.get(rel_path)):
                concurrent_changes.append(rel_path)
                if rel_path in base:
                    final_base[rel_path] = base[rel_path]
                continue
            _upload_file(folder, rel_path, data)
        final_base[rel_path] = digest
    for rel_path in to_delete_remote:
        if rel_path in final_files or _delete_from_replica(folder, rel_path, there.get(rel_path)):
            continue
        if _real_path(folder, rel_path).exists():
            concurrent_changes.append(rel_path)
            if rel_path in base:
                final_base[rel_path] = base[rel_path]

    # 10. Persist updated sync base for the next run.
    _save_state(memory, saved["target"], now.strftime("%Y-%m-%d %H:%M"), final_base)

    # 11. Build human-readable summary.
    if concurrent_changes:
        pushed_count = max(0, pushed_count - _count_meaningful(concurrent_changes))
    msg = sync._format_sync_message(
        pushed_count,
        pulled_count,
        conflicts,
        proposal_ids,
        other_where="was saved in memory history",
    )
    for rel_path, alt in side_by_side:
        msg += (
            " Binary file %s changed on both machines: kept this machine's version and saved the "
            "other version alongside it as %s." % (rel_path, alt.rpartition("/")[2])
        )
    if concurrent_changes:
        msg += (
            " Another machine was updating the shared folder at the same time; remaining files will "
            "sync on the next run."
        )
    return SyncResult(
        True,
        msg,
        pushed=pushed_count,
        pulled=pulled_count,
        conflicts=conflicts + [rel for rel, _ in side_by_side],
        proposals=proposal_ids,
    )


# --- Public API ---

def target_of(memory: Path) -> Optional[Path]:
    """Return the connected shared replica folder for `memory`, or `None` if disconnected."""
    saved = _read_state(Path(memory))["target"]
    return Path(saved) if saved else None


def is_replica(folder: Path) -> bool:
    """True when `folder` exists and contains a valid `memboard-sync.json` (or legacy `memboard-copia.json`)."""
    folder = Path(folder)
    try:
        if not folder.is_dir():
            return False
    except OSError:
        return False
    for marker_name in (MARKER, LEGACY_MARKER):
        marker_path = folder / marker_name
        try:
            if not marker_path.is_file():
                continue
            data = json.loads(marker_path.read_bytes().decode("utf-8"))
            if isinstance(data, dict):
                return True
        except (OSError, ValueError):
            continue
    return False


def _same_folder(a: str, b: Path) -> bool:
    return os.path.realpath(a) == os.path.realpath(str(b))


def _check_overlap(memory: Path, folder: Path) -> Optional[str]:
    own = Path(os.path.realpath(str(memory)))
    other = Path(os.path.realpath(str(folder)))
    if other == own or own in other.parents:
        return "The shared folder cannot be inside the memory: choose a folder outside it."
    if other in own.parents:
        return "The memory cannot be inside the shared folder: choose a folder that does not contain the memory."
    return None


def _is_empty_folder(folder: Path) -> bool:
    return not folder.exists() or not [p for p in folder.iterdir() if p.name != ".DS_Store"]


def _prepare_replica_folder(memory: Path, folder: Path) -> Optional[str]:
    err = _check_overlap(memory, folder)
    if err:
        return err
    if folder.exists() and not folder.is_dir():
        return "'%s' is a file, not a folder: choose an empty folder." % folder
    if _is_empty_folder(folder):
        folder.mkdir(parents=True, exist_ok=True)
        marker_text = json.dumps({"format": FORMAT, "about": ABOUT}, ensure_ascii=False, indent=1) + "\n"
        _write_bytes_atomic(folder, MARKER, marker_text.encode("utf-8"))
        return None
    if is_replica(folder):
        return None
    return (
        "Folder '%s' already contains other files and is not a shared replica: choose an empty folder, "
        "or an existing shared replica of this memory." % folder
    )


def connect(memory: Path, folder: Path) -> SyncResult:
    """Connect `memory` to `folder` as its shared folder replica (creating it if empty) without syncing yet."""
    memory = Path(memory)
    err = guard.check_memory(memory)
    if err:
        return SyncResult(False, err)
    raw = str(folder or "").strip()
    if not raw:
        return SyncResult(False, "Missing shared folder path.")
    resolved = Path(os.path.abspath(os.path.expanduser(raw)))
    try:
        with guard.lock(memory):
            err = _prepare_replica_folder(memory, resolved)
            if err:
                return SyncResult(False, err)
            prev = _read_state(memory)
            if prev["target"] is not None and _same_folder(prev["target"], resolved):
                last_sync, base = prev["last_sync"], prev["base"]
            else:
                last_sync, base = "", {}
            _save_state(memory, str(resolved), last_sync, base)
    except guard.BusyError:
        return SyncResult(False, sync.BUSY)
    except OSError as os_err:
        return SyncResult(
            False,
            "Could not prepare the shared folder (%s). Nothing was lost." % os_err.__class__.__name__,
        )
    return SyncResult(
        True,
        "Connected shared folder at %s. Nothing has been pushed or pulled yet—run sync to exchange changes."
        % resolved,
    )


def disconnect(memory: Path) -> SyncResult:
    """Disconnect `memory` from its shared folder replica without deleting any files on either side."""
    memory = Path(memory)
    err = guard.check_memory(memory)
    if err:
        return SyncResult(False, err)
    try:
        with guard.lock(memory):
            if _read_state(memory)["target"] is None:
                return SyncResult(True, "This memory was not connected to any shared folder.")
            _save_state(memory, None, "", {})
    except guard.BusyError:
        return SyncResult(False, sync.BUSY)
    except OSError as os_err:
        return SyncResult(
            False,
            "Could not disconnect the shared folder (%s). Nothing was lost." % os_err.__class__.__name__,
        )
    return SyncResult(
        True,
        "Disconnected: this memory is no longer shared. Local and shared folder files were left untouched.",
    )


def status(memory: Path) -> dict:
    """Read-only status of the shared folder replica for `memory`."""
    memory = Path(memory)
    info = {
        "kind": "folder",
        "remote": "",
        "reachable": False,
        "ahead": 0,
        "behind": 0,
        "last_sync": "",
    }
    saved = _read_state(memory)
    if saved["target"] is None:
        return info
    info["remote"] = saved["target"]
    info["last_sync"] = saved["last_sync"]
    folder = Path(saved["target"])
    try:
        if not is_replica(folder):
            return info
        info["reachable"] = True
        to_push, to_pull = _compare(
            _digests(_files(memory)),
            _digests(_files(folder)),
            saved["base"],
            _removed_pages(memory) | _removed_pages(folder),
        )
        info["ahead"], info["behind"] = _count_meaningful(to_push), _count_meaningful(to_pull)
    except OSError:
        pass
    return info


def sync_folder(memory: Path, author: str, now: Optional[datetime] = None) -> SyncResult:
    """Two-way sync between `memory` and its connected shared folder replica."""
    memory = Path(memory)
    now = now or datetime.now()
    err = guard.check_memory(memory) or guard.check_author_slug(author)
    if err:
        return SyncResult(False, err)
    if _read_state(memory)["target"] is None:
        return SyncResult(True, NOT_CONNECTED)
    try:
        with guard.lock(memory):
            return _run_sync(memory, author, now)
    except guard.BusyError:
        return SyncResult(False, sync.BUSY)
    except (OSError, ValueError) as run_err:
        return SyncResult(
            False,
            "Could not finish syncing with the shared folder (%s). Nothing was lost: completed files "
            "are intact and remaining ones will sync next time." % run_err.__class__.__name__,
        )


def pull_initial(folder: Path, memory: Path) -> SyncResult:
    """Bootstrap a local memory on a new machine from shared replica `folder` and leave it connected."""
    source = Path(os.path.abspath(os.path.expanduser(str(folder))))
    memory = Path(os.path.abspath(os.path.expanduser(str(memory))))
    try:
        if not is_replica(source):
            return SyncResult(False, "'%s' is not a shared replica of a memory. Nothing was touched." % source)
        if not paths.is_memory(source):
            return SyncResult(
                False,
                "Shared folder '%s' does not hold a memory yet: sync first from the machine that owns it. "
                "Nothing was touched." % source,
            )
        err = _check_overlap(memory, source)
        if err:
            return SyncResult(False, err)
        if memory.exists() and (not memory.is_dir() or not _is_empty_folder(memory)):
            return SyncResult(
                False,
                "'%s' already contains files: choose a new or empty folder to pull the memory into. "
                "Nothing was touched." % memory,
            )
        if _is_cloud_downloading(source):
            return SyncResult(False, DOWNLOADING)
        replica_files = _files(source)
        memory.mkdir(parents=True, exist_ok=True)
        base: Dict[str, str] = {}
        for rel_path in sorted(replica_files):
            data = replica_files[rel_path].read_bytes()
            _download_file(memory, rel_path, data)
            base[rel_path] = _sha256(data)
        _save_state(memory, str(source), datetime.now().strftime("%Y-%m-%d %H:%M"), base)
    except OSError as os_err:
        return SyncResult(
            False,
            "Could not pull memory from the shared folder (%s). Nothing was lost: the shared folder "
            "was left untouched. Retry with an empty destination folder." % os_err.__class__.__name__,
        )
    pulled = _count_meaningful(list(base))
    return SyncResult(
        True,
        "Pulled memory into %s from shared folder %s and connected it." % (memory, source),
        pulled=pulled,
    )
