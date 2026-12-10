"""Installer: places the `memboard` command and memory in a fixed location on this machine so both remain
available even when the source checkout lives on an unmounted external drive.

Handles three concerns:
1. Memory folder: keep in place, create empty, copy to a new folder, or pull from a shared replica.
2. Saved location pointer: recorded via `paths.remember`.
3. Command: a clean copy of the `memboard` package under the user data directory plus a small launcher script
   (on Windows, `memboard.cmd` for cmd.exe and PowerShell plus an `sh` launcher for Git Bash).

`plan()` is strictly read-only. `apply_plan()` executes the plan without ever modifying or deleting an existing
memory; the only directories it ever removes are its own staging directories (`code.new` and `code.prev`).
All paths derive from `home` and `env` rather than ambient process state.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import layout, paths

KEEP, CREATE, COPY, PULL = "keep", "create", "copy", "pull"
UP_TO_DATE, INSTALL, UPDATE, SELF = "up-to-date", "install", "update", "self"

MEMORY_FOLDER_NAME = "Memboard"
PACKAGE_NAME = "memboard"
BOOT_SCRIPT = "launch.py"
# Run as a script file rather than `python -m memboard` so Python resolves `memboard` adjacent to `launch.py`
# instead of picking up another `memboard/` directory in the caller's current working directory.
BOOT_TEXT = (
    '"""Created by `memboard install`: runs the adjacent installed copy of Memboard."""\n'
    "import runpy\n\n"
    'runpy.run_module("memboard", run_name="__main__", alter_sys=True)\n'
)

_UNSAFE_POSIX = '"$`\\\n\r'
_UNSAFE_WINDOWS = '"$`%\n\r'

_LOCK_FILES = ("history/.lock", "historial/.candado")
_TMP_SUFFIX = ".memboard-tmp"
_FINDER_JUNK = ".DS_Store"


class InstallError(Exception):
    pass


@dataclass
class Plan:
    memory: Path
    memory_action: str                    # KEEP, CREATE, COPY, or PULL
    current: Optional[Path]
    source_replica: Optional[Path]
    pages: int
    code_dir: Path
    launcher: Path
    launcher_action: str                  # UP_TO_DATE, INSTALL, UPDATE, or SELF
    in_path: bool
    saved_pointer: bool
    error: str = ""

    @property
    def changes(self) -> int:
        """Number of actions `apply_plan` would perform (memory, command, saved pointer)."""
        if self.error:
            return 0
        return (
            int(self.memory_action != KEEP)
            + int(self.launcher_action in (INSTALL, UPDATE))
            + int(not self.saved_pointer)
        )

    def has_changes(self) -> bool:
        return self.changes > 0


# --- Path helpers ---

def _is_windows(windows: Optional[bool]) -> bool:
    return (os.name == "nt") if windows is None else windows


def _home_and_env(home: Optional[Path], env: Optional[Dict[str, str]]) -> Tuple[Path, Dict[str, str]]:
    return (Path(home) if home is not None else Path.home()), (dict(os.environ) if env is None else env)


def _display_path(path: Path, home: Path) -> str:
    try:
        return "~/" + Path(path).relative_to(home).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _expand(raw: str, home: Path) -> Path:
    raw = raw.strip()
    if raw == "~":
        path = Path(home)
    elif raw.startswith("~/") or raw.startswith("~\\"):
        path = Path(home) / raw[2:]
    else:
        path = Path(raw)
    return Path(os.path.abspath(str(path)))


def _resolved(path: Path) -> Optional[Path]:
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError):
        return None


def _same_path(a: Optional[Path], b: Optional[Path]) -> bool:
    if a is None or b is None:
        return False
    ra, rb = _resolved(a), _resolved(b)
    return ra is not None and ra == rb


def _is_inside(child: Path, parent: Path) -> bool:
    rc, rp = _resolved(child), _resolved(parent)
    if rc is None or rp is None or rc == rp:
        return False
    try:
        rc.relative_to(rp)
        return True
    except ValueError:
        return False


def _is_empty_dir(folder: Path) -> bool:
    if not folder.exists() and not folder.is_symlink():
        return True
    if not folder.is_dir():
        return False
    try:
        return all(item.name == _FINDER_JUNK for item in folder.iterdir())
    except OSError:
        return False


def default_memory(home: Path) -> Path:
    return Path(home) / MEMORY_FOLDER_NAME


def _data_dir(home: Path, env: Dict[str, str], windows: Optional[bool]) -> Path:
    if _is_windows(windows):
        return Path(env.get("LOCALAPPDATA") or Path(home) / "AppData" / "Local")
    return Path(env.get("XDG_DATA_HOME") or Path(home) / ".local" / "share")


def code_folder(
    home: Path,
    env: Optional[Dict[str, str]] = None,
    windows: Optional[bool] = None,
) -> Path:
    """Directory where the installed package copy lives (`code/memboard/...`)."""
    home, env = _home_and_env(home, env)
    return _data_dir(home, env, windows) / "memboard" / "code"


def launcher_path(
    home: Path,
    env: Optional[Dict[str, str]] = None,
    windows: Optional[bool] = None,
) -> Path:
    """Executable launcher path invoked when running `memboard`."""
    home, env = _home_and_env(home, env)
    if _is_windows(windows):
        return _data_dir(home, env, windows) / "memboard" / "bin" / "memboard.cmd"
    return Path(home) / ".local" / "bin" / "memboard"


def _check_embeddable(raw: str, win: bool) -> None:
    if any(ch in raw for ch in (_UNSAFE_WINDOWS if win else _UNSAFE_POSIX)):
        raise InstallError(
            "Cannot install into %s: path contains special characters (quotes, $, %s, backticks, "
            "or newlines) that cannot be safely embedded in the launcher script. Choose a path without them."
            % (raw, "%" if win else "backslash")
        )


def _shell_text(launcher: Path, code_dir: Path, python: str) -> str:
    # `as_posix()` is the identity on macOS/Linux; on Windows it turns `C:\x` into `C:/x`, which Git Bash
    # reads as the same path and which needs no backslash escaping inside double quotes.
    return (
        "#!/bin/sh\n"
        "# Created by `memboard install`: runs the installed copy of Memboard.\n"
        'MEMBOARD_COMMAND="%s" PYTHONDONTWRITEBYTECODE=1 exec %s "%s" "$@"\n'
        % (Path(launcher).as_posix(), python, (Path(code_dir) / BOOT_SCRIPT).as_posix())
    )


def shell_launcher_path(launcher: Path) -> Path:
    """On Windows, the extensionless `sh` launcher placed next to `memboard.cmd` for Git Bash."""
    return Path(launcher).with_suffix("")


def launcher_script(launcher: Path, code_dir: Path, windows: Optional[bool] = None) -> str:
    """Generate the launcher script text, raising `InstallError` if paths contain unquotable characters."""
    win = _is_windows(windows)
    for raw in (str(launcher), str(code_dir)):
        # In a Windows path a backslash is only a separator: check the `/` form that the `sh` launcher embeds.
        _check_embeddable(Path(raw).as_posix() if not win else raw, win)
    if win:
        # `set "NAME=value"` and the quoted script path keep `&`, `^`, `(`, `)` and backslashes literal; `%` and `"`
        # are rejected above, and `!` stays literal because delayed expansion is turned off explicitly.
        lines = [
            "@echo off",
            "rem Created by memboard install: runs the installed copy of Memboard.",
            "setlocal DisableDelayedExpansion",
            'set "MEMBOARD_COMMAND=%s"' % launcher,
            'set "PYTHONDONTWRITEBYTECODE=1"',
            'python "%s" %%*' % (Path(code_dir) / BOOT_SCRIPT),
        ]
        return "\r\n".join(lines) + "\r\n"
    return _shell_text(launcher, code_dir, "python3")


def launcher_files(launcher: Path, code_dir: Path, windows: Optional[bool] = None) -> List[Tuple[Path, str]]:
    """Every launcher file `install` writes, with its expected text.

    On Windows, `memboard.cmd` serves `cmd.exe` and PowerShell, but Git Bash (where Claude Code runs its shell
    commands and hooks) does not resolve `.cmd` files by bare name, so an `sh` launcher named `memboard` sits
    next to it, as npm does with its own shims.
    """
    win = _is_windows(windows)
    files = [(Path(launcher), launcher_script(launcher, code_dir, win))]
    if win:
        shell = shell_launcher_path(launcher)
        files.append((shell, _shell_text(shell, code_dir, "python")))
    return files


def _dir_in_path(folder: Path, home: Path, env: Dict[str, str]) -> bool:
    for entry in (env.get("PATH") or "").split(os.pathsep):
        if entry.strip() and _same_path(_expand(entry, home), folder):
            return True
    return False


# --- Inspecting package files ---

def _skip_pkg_entry(name: str) -> bool:
    return name == "__pycache__" or name.startswith(".") or name.endswith(".pyc")


def _file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(str(path), "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _package_files(pkg_dir: Path) -> List[str]:
    if not pkg_dir.is_dir():
        return []
    out: List[str] = []
    for root, dirs, files in os.walk(str(pkg_dir)):
        base = Path(root)
        dirs[:] = sorted(d for d in dirs if not _skip_pkg_entry(d) and not (base / d).is_symlink())
        for name in sorted(files):
            path = base / name
            if _skip_pkg_entry(name) or path.is_symlink() or not path.is_file():
                continue
            out.append(path.relative_to(pkg_dir).as_posix())
    return out


def _package_digests(pkg_dir: Path) -> Dict[str, str]:
    return {rel: _file_sha256(pkg_dir / rel) for rel in _package_files(pkg_dir)}


def _launcher_up_to_date(launcher: Path, expected: str, win: bool) -> bool:
    try:
        if launcher.read_bytes() != expected.encode("utf-8"):
            return False
    except OSError:
        return False
    return win or os.access(str(launcher), os.X_OK)


def _boot_up_to_date(code_dir: Path) -> bool:
    try:
        return (code_dir / BOOT_SCRIPT).read_bytes() == BOOT_TEXT.encode("utf-8")
    except OSError:
        return False


# --- Planning ---

def _count_pages(memory: Path) -> int:
    seen = set()
    for folder in (memory / layout.PAGES_DIR, memory / layout.LEGACY_PAGES_DIR):
        if folder.is_dir():
            for path in folder.glob("*.md"):
                if path.is_file():
                    seen.add(path.stem)
    return len(seen)


def _quote_for_cli(path: Path, home: Path) -> str:
    shown = _display_path(path, home)
    return '"%s"' % shown if " " in shown else shown


def _plan_memory(
    home: Path,
    current: Optional[Path],
    into: Optional[str],
    from_replica: Optional[str],
) -> Tuple[Path, str, Optional[Path], str]:
    if from_replica:
        dest = _expand(into, home) if into else default_memory(home)
        replica = _expand(from_replica, home)
        from . import folder_sync

        if not folder_sync.is_replica(replica):
            return dest, PULL, replica, "No shared memory replica found in %s." % _display_path(replica, home)
        if paths.is_memory(dest):
            return (
                dest,
                PULL,
                replica,
                "%s already holds a memory. Choose a new or empty folder to pull the shared replica into."
                % _display_path(dest, home),
            )
        if not _is_empty_dir(dest):
            return (
                dest,
                PULL,
                replica,
                "%s already contains other files. Pull the memory into a new or empty folder."
                % _display_path(dest, home),
            )
        return dest, PULL, replica, ""

    if not into:
        if current is not None:
            return current, KEEP, None, ""
        dest = default_memory(home)
        if paths.is_memory(dest):
            return dest, KEEP, None, ""
        if not _is_empty_dir(dest):
            return (
                dest,
                CREATE,
                None,
                "%s already contains other files and is not a memory (missing `MEMORY.md`). "
                "Pass `--into <folder>` pointing to a new or empty folder." % _display_path(dest, home),
            )
        return dest, CREATE, None, ""

    dest = _expand(into, home)
    if paths.is_memory(dest):
        if current is None or _same_path(dest, current):
            return (current if current is not None else dest), KEEP, None, ""
        return (
            dest,
            KEEP,
            None,
            "%s already holds another memory. To switch to it: `memboard use %s`. "
            "To copy your memory from %s, choose an empty folder."
            % (_display_path(dest, home), _quote_for_cli(dest, home), _display_path(current, home)),
        )
    if current is not None and _is_inside(dest, current):
        return (
            dest,
            COPY,
            None,
            "%s is inside your current memory at %s: one memory cannot live inside another. "
            "Choose a folder outside it." % (_display_path(dest, home), _display_path(current, home)),
        )
    if current is not None and _is_inside(current, dest):
        return (
            dest,
            COPY,
            None,
            "Your current memory at %s is inside %s: one memory cannot live inside another. "
            "Choose a folder that does not contain it."
            % (_display_path(current, home), _display_path(dest, home)),
        )
    if not _is_empty_dir(dest):
        return (
            dest,
            COPY if current is not None else CREATE,
            None,
            "%s already contains other files and is not a memory (missing `MEMORY.md`). "
            "Choose a new or empty folder." % _display_path(dest, home),
        )
    return dest, (COPY if current is not None else CREATE), None, ""


def plan(
    home: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    current: Optional[Path] = None,
    into: Optional[str] = None,
    from_replica: Optional[str] = None,
    source_pkg: Optional[Path] = None,
    windows: Optional[bool] = None,
) -> Plan:
    """Build a read-only installation plan for this machine."""
    home, env = _home_and_env(home, env)
    win = _is_windows(windows)
    src = Path(source_pkg) if source_pkg is not None else Path(__file__).resolve().parent
    active = Path(os.path.abspath(str(current))) if current is not None and paths.is_memory(Path(current)) else None

    memory, mem_action, replica_dir, error = _plan_memory(home, active, into, from_replica)
    page_count = 0
    if not error and mem_action == COPY and active is not None:
        page_count = _count_pages(active)
    elif not error and mem_action == KEEP:
        page_count = _count_pages(memory)

    code_dir = code_folder(home, env, win)
    launcher = launcher_path(home, env, win)
    installed_pkg = code_dir / PACKAGE_NAME
    launcher_action = INSTALL
    try:
        expected_launchers: Optional[List[Tuple[Path, str]]] = launcher_files(launcher, code_dir, win)
    except InstallError as exc:
        expected_launchers = None
        error = error or str(exc)
    if installed_pkg.is_dir() and _same_path(src, installed_pkg):
        launcher_action = SELF
    elif installed_pkg.is_dir():
        matches = (
            expected_launchers is not None
            and _package_digests(src) == _package_digests(installed_pkg)
            and _boot_up_to_date(code_dir)
            and all(_launcher_up_to_date(path, text, win) for path, text in expected_launchers)
        )
        launcher_action = UP_TO_DATE if matches else UPDATE

    saved_pointer = _same_path(paths.locate(None, home, env, cwd=home), memory)
    return Plan(
        memory=memory,
        memory_action=mem_action,
        current=active,
        source_replica=replica_dir,
        pages=page_count,
        code_dir=code_dir,
        launcher=launcher,
        launcher_action=launcher_action,
        in_path=_dir_in_path(launcher.parent, home, env),
        saved_pointer=saved_pointer,
        error=error,
    )


# --- Human-readable plan formatting ---

def _missing_path_notice(p: Plan, home: Path) -> str:
    return (
        "One step left for you: folder %s is not in PATH (where your terminal looks for commands). "
        "Add it to PATH; meanwhile, invoke it by its full path: %s"
        % (_display_path(p.launcher.parent, home), _display_path(p.launcher, home))
    )


def _pages_label(count: int) -> str:
    return "1 page" if count == 1 else "%d pages" % count


def format_plan(p: Plan, home: Optional[Path] = None) -> str:
    """Render `p` in plain language without technical jargon."""
    if p.error:
        return p.error
    home = Path(home) if home is not None else Path.home()
    mem_shown = _display_path(p.memory, home)
    lines: List[str] = []
    if p.memory_action == KEEP:
        lines.append("Your memory lives in %s (%s) and stays there." % (mem_shown, _pages_label(p.pages)))
    elif p.memory_action == CREATE:
        lines.append("No existing memory found. Would create a new empty memory in %s." % mem_shown)
    elif p.memory_action == COPY:
        lines.append(
            "Your memory is in %s (%s). Would copy it in full to %s, leaving the original intact."
            % (_display_path(p.current, home) if p.current else "another folder", _pages_label(p.pages), mem_shown)
        )
    else:
        lines.append(
            "Would pull your memory from shared folder %s into %s."
            % (_display_path(p.source_replica, home) if p.source_replica else "another folder", mem_shown)
        )
    if not p.saved_pointer:
        lines.append(
            "Would record %s as your default memory location so commands find it from any folder." % mem_shown
        )

    launcher_shown = _display_path(p.launcher, home)
    if p.launcher_action == INSTALL:
        lines.append(
            "Would install the command at %s with its program files in %s."
            % (launcher_shown, _display_path(p.code_dir, home))
        )
    elif p.launcher_action == UPDATE:
        lines.append("Command at %s is outdated: would update it to this version." % launcher_shown)
    elif p.launcher_action == UP_TO_DATE:
        lines.append("Command at %s is already up to date." % launcher_shown)
    else:
        lines.append(
            "You are running the already-installed command at %s. To update it, run install from the newer checkout."
            % launcher_shown
        )
    if not p.in_path:
        lines.append(_missing_path_notice(p, home))
    if not p.has_changes():
        lines.append("Nothing to change.")
    return "\n".join(lines)


# --- Applying the plan ---

def _create_empty_memory(folder: Path) -> None:
    from . import TEMPLATE_DIR

    folder.mkdir(parents=True, exist_ok=True)
    for md_file in sorted(TEMPLATE_DIR.glob("*.md")):
        shutil.copyfile(str(md_file), str(folder / md_file.name))
    (folder / layout.PAGES_DIR).mkdir(exist_ok=True)


def _skip_on_copy(rel_path: str, name: str) -> bool:
    return rel_path in _LOCK_FILES or name == _FINDER_JUNK or name.endswith(_TMP_SUFFIX)


def _copy_memory_tree(src: Path, dst: Path) -> Tuple[List[str], List[str]]:
    copied: List[str] = []
    skipped_links: List[str] = []
    dst.mkdir(parents=True, exist_ok=True)
    for root, dirs, files in os.walk(str(src)):
        base = Path(root)
        for dirname in list(dirs):
            if (base / dirname).is_symlink():
                skipped_links.append((base / dirname).relative_to(src).as_posix())
                dirs.remove(dirname)
        dirs.sort()
        for name in sorted(files):
            path = base / name
            rel = path.relative_to(src).as_posix()
            if path.is_symlink():
                skipped_links.append(rel)
                continue
            if _skip_on_copy(rel, name) or not path.is_file():
                continue
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(path), str(target))
            copied.append(rel)
    return copied, skipped_links


def _copy_memory_under_lock(p: Plan, home: Path) -> Tuple[bool, List[str]]:
    from . import guard

    src = p.current
    dst = p.memory
    if src is None:
        return False, ["Current memory location is unknown: nothing was copied."]
    src_shown = _display_path(src, home)
    dst_shown = _display_path(dst, home)
    try:
        with guard.lock(src):
            try:
                copied, skipped_links = _copy_memory_tree(src, dst)
            except OSError as err:
                return False, [
                    "Could not copy memory to %s (%s). Your original memory remains intact in %s."
                    % (dst_shown, err, src_shown)
                ]
            mismatched = []
            for rel in copied:
                try:
                    if _file_sha256(src / rel) != _file_sha256(dst / rel):
                        mismatched.append(rel)
                except OSError:
                    mismatched.append(rel)
    except guard.BusyError:
        return False, [
            "Your memory in %s is currently busy (another agent is writing). Nothing was copied; try again shortly."
            % src_shown
        ]
    if mismatched:
        return False, [
            "Copied files in %s did not match the original for: %s. Default pointer was not changed; "
            "your original memory remains intact in %s." % (dst_shown, ", ".join(mismatched), src_shown)
        ]
    lines = [
        "Copied memory to %s (%s). Original memory remains intact in %s."
        % (dst_shown, _pages_label(p.pages), src_shown)
    ]
    if skipped_links:
        lines.append("Skipped external links: %s." % ", ".join(skipped_links))
    return True, lines


def _remove_staging_dir(folder: Path) -> None:
    if folder.is_symlink() or folder.is_file():
        folder.unlink()
    elif folder.exists():
        shutil.rmtree(str(folder))


def _install_code(src_pkg: Path, code_dir: Path) -> None:
    new_dir = code_dir.with_name(code_dir.name + ".new")
    prev_dir = code_dir.with_name(code_dir.name + ".prev")
    _remove_staging_dir(new_dir)
    pkg_dst = new_dir / PACKAGE_NAME
    for rel in _package_files(src_pkg):
        target = pkg_dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(src_pkg / rel), str(target))
    if _package_digests(pkg_dst) != _package_digests(src_pkg):
        _remove_staging_dir(new_dir)
        raise OSError("installed program files did not match source")
    (new_dir / BOOT_SCRIPT).write_bytes(BOOT_TEXT.encode("utf-8"))
    if code_dir.exists():
        _remove_staging_dir(prev_dir)
        os.replace(str(code_dir), str(prev_dir))
    try:
        os.replace(str(new_dir), str(code_dir))
    except OSError:
        if prev_dir.exists() and not code_dir.exists():
            os.replace(str(prev_dir), str(code_dir))
        raise
    try:
        _remove_staging_dir(prev_dir)
    except OSError:
        pass


def _write_launcher(launcher: Path, text: str, win: bool) -> None:
    launcher.parent.mkdir(parents=True, exist_ok=True)
    tmp = launcher.with_name(launcher.name + _TMP_SUFFIX)
    try:
        tmp.write_bytes(text.encode("utf-8"))
        if not win:
            os.chmod(str(tmp), 0o755)
        os.replace(str(tmp), str(launcher))
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def apply_plan(
    p: Plan,
    home: Optional[Path] = None,
    env: Optional[Dict[str, str]] = None,
    source_pkg: Optional[Path] = None,
    windows: Optional[bool] = None,
) -> List[str]:
    """Execute `p` and return plain-language status lines describing each step."""
    if p.error:
        return [p.error]
    home, env = _home_and_env(home, env)
    win = _is_windows(windows)
    src_pkg = Path(source_pkg) if source_pkg is not None else Path(__file__).resolve().parent
    mem_shown = _display_path(p.memory, home)
    notes: List[str] = []

    # 1. Memory folder.
    if p.memory_action in (CREATE, COPY, PULL) and not _is_empty_dir(p.memory):
        return [
            "Files appeared in %s after the plan was created: nothing was touched. Run install again to inspect."
            % mem_shown
        ]
    if p.memory_action == CREATE:
        try:
            _create_empty_memory(p.memory)
        except OSError as err:
            return ["Could not create memory in %s (%s)." % (mem_shown, err)]
        notes.append("Created a new empty memory in %s." % mem_shown)
    elif p.memory_action == COPY:
        ok, copy_lines = _copy_memory_under_lock(p, home)
        notes += copy_lines
        if not ok:
            return notes
    elif p.memory_action == PULL:
        from . import folder_sync

        assert p.source_replica is not None
        res = folder_sync.pull_initial(p.source_replica, p.memory)
        if not res.ok:
            return notes + [res.message]
        notes.append(
            "Pulled memory from shared folder %s into %s and connected it."
            % (_display_path(p.source_replica, home), mem_shown)
        )
    else:
        notes.append("Your memory stays in %s." % mem_shown)

    # 2. Default location pointer.
    if not p.saved_pointer:
        try:
            paths.remember(p.memory, home, env)
            notes.append("Recorded %s as your default memory location." % mem_shown)
        except OSError as err:
            notes.append("Could not record default memory location %s (%s)." % (mem_shown, err))

    # 3. Installed package & launcher.
    launcher_shown = _display_path(p.launcher, home)
    if p.launcher_action in (INSTALL, UPDATE):
        try:
            scripts = launcher_files(p.launcher, p.code_dir, win)
        except InstallError as exc:
            return notes + [str(exc)]
        try:
            _install_code(src_pkg, p.code_dir)
        except OSError as err:
            return notes + [
                "Could not install program files into %s (%s); kept previous version."
                % (_display_path(p.code_dir, home), err)
            ]
        try:
            for path, text in scripts:
                _write_launcher(path, text, win)
        except OSError as err:
            return notes + [
                "Could not write launcher at %s (%s); kept previous launcher." % (launcher_shown, err)
            ]
        notes.append(
            ("Installed command at %s." if p.launcher_action == INSTALL else "Updated command at %s.")
            % launcher_shown
        )
    elif p.launcher_action == UP_TO_DATE:
        notes.append("Command at %s was already up to date." % launcher_shown)
    else:
        notes.append("Running the installed command at %s: left untouched." % launcher_shown)

    if not p.in_path:
        notes.append(_missing_path_notice(p, home))
    return notes
