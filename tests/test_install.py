"""Unit tests for the fixed-location installer (`install.py`)."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Dict
from unittest import mock

import memboard
from memboard import folder_sync, guard, install, paths

from .test_sync import build_memory

FIXED_GREETING = "hello from fake memboard"


def make_fake_package(folder: Path) -> Path:
    """Create a tiny synthetic `memboard` package with assets, `__pycache__`, and a dotfile."""
    pkg = folder / "memboard"
    (pkg / "views").mkdir(parents=True)
    (pkg / "__pycache__").mkdir()
    (pkg / "__init__.py").write_bytes(b'"""Fake memboard."""\n')
    (pkg / "__main__.py").write_bytes(('print("%s")\n' % FIXED_GREETING).encode("utf-8"))
    (pkg / "views" / "x.js").write_bytes(b"var x = 1;\n")
    (pkg / "__pycache__" / "x.pyc").write_bytes(b"\x00not code")
    (pkg / ".hidden").write_bytes(b"should not copy\n")
    return pkg


def snapshot(folder: Path) -> Dict[str, bytes]:
    out: Dict[str, bytes] = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[p.relative_to(folder).as_posix()] = p.read_bytes()
    return out


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.home / ".local" / "bin"
        self.env = {
            "PATH": os.pathsep.join([str(self.bin), "/usr/bin", "/bin"]),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
        }
        self.source = make_fake_package(self.root / "repo")
        self.code_dir = self.home / ".local" / "share" / "memboard" / "code"
        self.launcher = self.bin / "memboard"
        self.pointer = self.home / ".config" / "memboard" / "memory"

    def make_plan(self, **opts):
        opts.setdefault("source_pkg", self.source)
        opts.setdefault("windows", False)
        env = opts.pop("env", self.env)
        return install.plan(self.home, env, **opts)

    def apply(self, plan_obj, **opts):
        opts.setdefault("source_pkg", self.source)
        opts.setdefault("windows", False)
        env = opts.pop("env", self.env)
        return install.apply_plan(plan_obj, self.home, env, **opts)

    def saved_memory(self):
        return paths.locate(None, self.home, self.env, cwd=self.home)

    def run_launcher(self, *args: str):
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "PYTHONIOENCODING": "utf-8",
        }
        return subprocess.run(
            [str(self.launcher)] + list(args),
            cwd=str(self.root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )

    def test_fresh_install_creates_memory_installs_command_and_saves_pointer(self):
        p = self.make_plan()
        self.assertEqual(p.error, "")
        self.assertEqual(p.memory_action, install.CREATE)
        self.assertEqual(p.memory, self.home / "Memboard")
        self.assertEqual(p.launcher_action, install.INSTALL)
        self.assertEqual(p.code_dir, self.code_dir)
        self.assertEqual(p.launcher, self.launcher)
        self.assertFalse(p.saved_pointer)
        self.assertEqual(p.changes, 3)

        done = self.apply(p)
        memory = self.home / "Memboard"
        self.assertTrue((memory / "MEMORY.md").is_file(), done)
        self.assertTrue((memory / "pages").is_dir())
        self.assertTrue((self.code_dir / "memboard" / "__main__.py").is_file())
        self.assertTrue((self.code_dir / "memboard" / "views" / "x.js").is_file())
        self.assertTrue(self.launcher.is_file())
        if os.name != "nt":
            self.assertEqual(os.stat(str(self.launcher)).st_mode & 0o777, 0o755)
        self.assertEqual(self.saved_memory(), memory)
        self.assertTrue(any("~/.local/bin/memboard" in line for line in done), done)
        self.assertTrue(any("default memory location" in line for line in done), done)

        again = self.make_plan(current=memory)
        self.assertEqual(again.error, "")
        self.assertEqual(again.memory_action, install.KEEP)
        self.assertEqual(again.launcher_action, install.UP_TO_DATE)
        self.assertTrue(again.saved_pointer)
        self.assertEqual(again.changes, 0)
        self.assertEqual(self.make_plan().memory_action, install.KEEP)

    def test_existing_memory_elsewhere_stays_in_place_and_is_remembered(self):
        other = build_memory(self.root / "drive" / "memory")
        before = snapshot(other)
        p = self.make_plan(current=other)
        self.assertEqual(p.error, "")
        self.assertEqual(p.memory_action, install.KEEP)
        self.assertEqual(p.memory, other)
        self.assertEqual(p.pages, 1)
        self.assertFalse(p.saved_pointer)

        self.apply(p)
        self.assertFalse((self.home / "Memboard").exists())
        self.assertEqual(self.saved_memory(), other)
        self.assertEqual(snapshot(other), before)

    def test_into_empty_folder_copies_everything_without_modifying_original(self):
        current = build_memory(self.root / "drive" / "memory")
        (current / ".git" / "objects").mkdir(parents=True)
        (current / ".git" / "HEAD").write_bytes(b"ref: refs/heads/main\n")
        (current / ".git" / "objects" / "ab").write_bytes(b"\x01\x02\x03")
        (current / ".local").mkdir()
        (current / ".local" / "settings.json").write_bytes(b"{}\n")
        (current / "history").mkdir()
        (current / "history" / "log.jsonl").write_bytes(b'{"id": "x"}\n')
        (current / "pages" / "x.memboard-tmp").write_bytes(b"partial")
        (current / ".DS_Store").write_bytes(b"finder")
        linked = False
        if os.name != "nt":
            try:
                os.symlink(str(current / "MEMORY.md"), str(current / "link.md"))
                linked = True
            except OSError:
                linked = False
        before = snapshot(current)
        dest = self.root / "new" / "memory"

        p = self.make_plan(current=current, into=str(dest))
        self.assertEqual(p.error, "")
        self.assertEqual(p.memory_action, install.COPY)
        self.assertEqual(p.memory, dest)
        self.assertEqual(p.current, current)
        self.assertEqual(p.pages, 1)
        self.assertIn("intact", install.format_plan(p, self.home))

        done = self.apply(p)
        expected = {
            rel: data
            for rel, data in before.items()
            if not rel.endswith(".memboard-tmp") and not rel.endswith(".DS_Store")
        }
        self.assertEqual(snapshot(dest), expected)
        self.assertIn(".git/HEAD", snapshot(dest))
        self.assertIn(".local/settings.json", snapshot(dest))
        self.assertFalse((dest / "history" / ".lock").exists())
        self.assertFalse((dest / "pages" / "x.memboard-tmp").exists())
        self.assertFalse((dest / ".DS_Store").exists())
        self.assertEqual(snapshot(current), before)
        self.assertFalse((current / "history" / ".lock").exists())
        self.assertEqual(self.saved_memory(), dest)
        self.assertTrue(any("remains intact" in line for line in done), done)
        if linked:
            self.assertFalse((dest / "link.md").exists())
            self.assertTrue(any("link.md" in line for line in done), done)

    def test_from_shared_replica_pulls_and_stays_connected(self):
        other = build_memory(self.root / "other-machine" / "memory")
        shared = self.root / "drive" / "replica"
        self.assertTrue(folder_sync.connect(other, shared).ok)
        noted = guard.note(other, "recipes", "codex", "# Recipes\n\nBread.\n", summary="Bread")
        self.assertTrue(noted.ok, noted.message)
        self.assertTrue(folder_sync.sync_folder(other, "codex").ok)
        on_replica = snapshot(shared)

        p = self.make_plan(from_replica=str(shared))
        self.assertEqual(p.error, "")
        self.assertEqual(p.memory_action, install.PULL)
        self.assertEqual(p.memory, self.home / "Memboard")
        self.assertEqual(p.source_replica, shared)
        self.assertFalse((self.home / "Memboard").exists())
        self.assertIn("shared folder", install.format_plan(p, self.home))

        done = self.apply(p)
        memory = self.home / "Memboard"
        self.assertTrue(any("Pulled memory from shared folder" in line for line in done), done)
        self.assertEqual((memory / "pages" / "recipes.md").read_bytes(), (other / "pages" / "recipes.md").read_bytes())
        self.assertEqual(folder_sync.target_of(memory), shared)
        self.assertEqual(self.saved_memory(), memory)
        self.assertEqual(snapshot(shared), on_replica)
        self.assertIn("already up to date", folder_sync.sync_folder(memory, "claude-code").message)

        self.assertIn("already holds a memory", self.make_plan(from_replica=str(shared)).error)
        self.assertIn("No shared memory replica", self.make_plan(from_replica=str(self.root / "missing"), into="~/Other").error)
        self.assertFalse((self.home / "Other").exists())

    def test_busy_memory_blocks_copy(self):
        current = build_memory(self.root / "drive" / "memory")
        (current / "history").mkdir()
        (current / "history" / ".lock").write_bytes(b"123")
        dest = self.root / "new"
        p = self.make_plan(current=current, into=str(dest))
        with mock.patch.object(guard, "LOCK_WAIT", 0.2):
            done = self.apply(p)
        self.assertTrue(any("currently busy" in line for line in done), done)
        self.assertFalse(dest.exists() and any(dest.iterdir()))
        self.assertFalse(self.pointer.exists())
        self.assertFalse(self.launcher.exists())

    def test_into_different_existing_memory_is_an_error(self):
        current = build_memory(self.root / "a")
        other = build_memory(self.root / "b")
        p = self.make_plan(current=current, into=str(other))
        self.assertIn("already holds another memory", p.error)
        self.assertIn("memboard use", p.error)
        self.assertEqual(p.changes, 0)
        self.assertEqual(install.format_plan(p, self.home), p.error)
        self.assertEqual(self.apply(p), [p.error])
        self.assertFalse(self.code_dir.exists())
        self.assertFalse(self.launcher.exists())
        self.assertFalse(self.pointer.exists())

        self.assertEqual(self.make_plan(current=current, into=str(current)).memory_action, install.KEEP)
        alone = self.make_plan(into=str(other))
        self.assertEqual((alone.error, alone.memory_action, alone.memory), ("", install.KEEP, other))

    def test_into_nested_inside_memory_or_parent_is_rejected(self):
        current = build_memory(self.root / "a")
        self.assertIn("inside your current memory", self.make_plan(current=current, into=str(current / "nested")).error)
        self.assertIn("inside", self.make_plan(current=current, into=str(self.root)).error)

    def test_into_non_empty_folder_without_memory_fails(self):
        stuff = self.root / "stuff"
        stuff.mkdir()
        (stuff / "note.txt").write_bytes(b"hi")
        p = self.make_plan(into=str(stuff))
        self.assertIn("other files", p.error)
        self.assertEqual(self.apply(p), [p.error])
        self.assertEqual(snapshot(stuff), {"note.txt": b"hi"})

        almost_empty = self.root / "almost-empty"
        almost_empty.mkdir()
        (almost_empty / ".DS_Store").write_bytes(b"x")
        p = self.make_plan(into=str(almost_empty))
        self.assertEqual((p.error, p.memory_action), ("", install.CREATE))

        (self.home / "Memboard").mkdir()
        (self.home / "Memboard" / "photo.jpg").write_bytes(b"x")
        self.assertIn("other files", self.make_plan().error)

    def test_tilde_path_expands_from_home(self):
        p = self.make_plan(into="~/notes/memory")
        self.assertEqual(p.memory, self.home / "notes" / "memory")
        self.assertEqual(p.memory_action, install.CREATE)

    def test_command_updates_cleanly_without_leftovers(self):
        self.apply(self.make_plan())
        memory = self.home / "Memboard"
        self.assertFalse((self.code_dir / "memboard" / "__pycache__").exists())
        self.assertFalse((self.code_dir / "memboard" / ".hidden").exists())

        (self.source / "views" / "x.js").write_bytes(b"var x = 2;\n")
        p = self.make_plan(current=memory)
        self.assertEqual(p.launcher_action, install.UPDATE)
        self.assertEqual(p.changes, 1)
        done = self.apply(p)
        self.assertTrue(any("Updated command" in line for line in done), done)
        self.assertEqual((self.code_dir / "memboard" / "views" / "x.js").read_bytes(), b"var x = 2;\n")
        self.assertFalse(self.code_dir.with_name("code.new").exists())
        self.assertFalse(self.code_dir.with_name("code.prev").exists())
        self.assertFalse((self.code_dir / "memboard" / "__pycache__").exists())
        self.assertFalse((self.code_dir / "memboard" / ".hidden").exists())
        self.assertEqual(self.make_plan(current=memory).launcher_action, install.UP_TO_DATE)

        (self.source / ".other").write_bytes(b"x")
        self.assertEqual(self.make_plan(current=memory).launcher_action, install.UP_TO_DATE)

        self.launcher.write_bytes(b"#!/bin/sh\necho something else\n")
        self.assertEqual(self.make_plan(current=memory).launcher_action, install.UPDATE)
        self.apply(self.make_plan(current=memory))
        self.assertEqual(self.make_plan(current=memory).launcher_action, install.UP_TO_DATE)

        self_plan = self.make_plan(current=memory, source_pkg=self.code_dir / "memboard")
        self.assertEqual(self_plan.launcher_action, install.SELF)
        self.assertEqual(self_plan.changes, 0)

    def test_leftover_staging_directories_cleaned_up(self):
        new_dir = self.code_dir.with_name("code.new")
        (new_dir / "memboard").mkdir(parents=True)
        (new_dir / "memboard" / "junk.py").write_bytes(b"x")
        prev_dir = self.code_dir.with_name("code.prev")
        prev_dir.mkdir(parents=True)
        self.apply(self.make_plan())
        self.assertFalse(new_dir.exists())
        self.assertFalse(prev_dir.exists())
        self.assertFalse((self.code_dir / "memboard" / "junk.py").exists())
        self.assertTrue((self.code_dir / "memboard" / "__main__.py").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX shell launcher runs on macOS/Linux")
    @unittest.skipUnless(shutil.which("python3"), "python3 executable required")
    def test_launcher_executes_installed_copy(self):
        self.apply(self.make_plan())
        proc = self.run_launcher()
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIn(FIXED_GREETING, proc.stdout.decode("utf-8"))

    @unittest.skipIf(os.name == "nt", "POSIX shell launcher runs on macOS/Linux")
    @unittest.skipUnless(shutil.which("python3"), "python3 executable required")
    def test_real_package_installation_runs(self):
        real = Path(memboard.__file__).resolve().parent
        p = self.make_plan(source_pkg=real)
        self.assertEqual(p.launcher_action, install.INSTALL)
        self.apply(p, source_pkg=real)
        self.assertTrue((self.code_dir / "memboard" / "template").is_dir())
        self.assertFalse((self.code_dir / "memboard" / "__pycache__").exists())
        self.assertEqual(self.make_plan(source_pkg=real, current=self.home / "Memboard").launcher_action, install.UP_TO_DATE)

    @unittest.skipIf(os.name == "nt", "POSIX shell launcher runs on macOS/Linux")
    @unittest.skipUnless(shutil.which("python3"), "python3 executable required")
    def test_launcher_ignores_cwd_memboard_package(self):
        self.apply(self.make_plan())
        other = self.root / "other-cwd"
        (other / "memboard").mkdir(parents=True)
        (other / "memboard" / "__init__.py").write_bytes(b"")
        (other / "memboard" / "__main__.py").write_bytes(b"print('from cwd')\n")
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(self.home), "USERPROFILE": str(self.home)}
        proc = subprocess.run(
            [str(self.launcher)],
            cwd=str(other),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        out = proc.stdout.decode("utf-8")
        self.assertIn(FIXED_GREETING, out)
        self.assertNotIn("from cwd", out)
        (self.code_dir / install.BOOT_SCRIPT).unlink()
        self.assertEqual(self.make_plan().launcher_action, install.UPDATE)

    def test_windows_launcher_generation(self):
        local = self.root / "local"
        env = dict(self.env, LOCALAPPDATA=str(local))
        p = self.make_plan(env=env, windows=True)
        self.assertEqual(p.error, "")
        self.assertEqual(p.code_dir, local / "memboard" / "code")
        self.assertEqual(p.launcher, local / "memboard" / "bin" / "memboard.cmd")
        text = install.launcher_script(p.launcher, p.code_dir, windows=True)
        self.assertTrue(text.startswith("@echo off\r\n"))
        self.assertIn('set "MEMBOARD_COMMAND=%s"\r\n' % p.launcher, text)
        self.assertIn("setlocal DisableDelayedExpansion\r\n", text)
        self.assertIn('python "%s" %%*\r\n' % (p.code_dir / install.BOOT_SCRIPT), text)
        self.assertNotIn("-m memboard", text)
        self.assertNotIn("\n", text.replace("\r\n", ""))
        self.assertTrue(text.endswith("\r\n"))

        self.apply(p, env=env, windows=True)
        self.assertEqual(p.launcher.read_bytes(), text.encode("utf-8"))
        self.assertTrue((p.code_dir / "memboard" / "__main__.py").is_file())
        # Git Bash does not run `memboard.cmd` by its bare name: an `sh` launcher with LF endings sits next to it.
        shell = p.launcher.parent / "memboard"
        self.assertEqual(install.shell_launcher_path(p.launcher), shell)
        self.assertEqual(
            shell.read_bytes().decode("utf-8"),
            "#!/bin/sh\n"
            "# Created by `memboard install`: runs the installed copy of Memboard.\n"
            'MEMBOARD_COMMAND="%s" PYTHONDONTWRITEBYTECODE=1 exec python "%s" "$@"\n'
            % (shell.as_posix(), (p.code_dir / install.BOOT_SCRIPT).as_posix()),
        )
        self.assertEqual(self.make_plan(env=env, windows=True).launcher_action, install.UP_TO_DATE)
        shell.unlink()
        self.assertEqual(self.make_plan(env=env, windows=True).launcher_action, install.UPDATE)
        default_win = self.make_plan(windows=True)
        self.assertEqual(default_win.code_dir, self.home / "AppData" / "Local" / "memboard" / "code")

    def test_posix_launcher_generation(self):
        text = install.launcher_script(self.launcher, self.code_dir, windows=False)
        self.assertEqual(
            text,
            "#!/bin/sh\n"
            "# Created by `memboard install`: runs the installed copy of Memboard.\n"
            'MEMBOARD_COMMAND="%s" PYTHONDONTWRITEBYTECODE=1 exec python3 "%s" "$@"\n'
            % (self.launcher.as_posix(), (self.code_dir / install.BOOT_SCRIPT).as_posix()),
        )

    def test_unsafe_characters_in_path_are_rejected(self):
        for bad in ('with"quotes', "with$dollar"):
            env = dict(self.env, XDG_DATA_HOME=str(self.root / bad))
            p = self.make_plan(env=env)
            self.assertIn("special characters", p.error, bad)
            self.assertIn(bad, p.error)
            self.assertEqual(self.apply(p, env=env), [p.error])
            self.assertFalse((self.root / bad).exists())
            self.assertFalse(self.launcher.exists())
            self.assertFalse((self.home / "Memboard").exists())
        if os.name != "nt":
            # On Windows a backslash is a separator and cannot be part of a folder name.
            with self.assertRaises(install.InstallError):
                install.launcher_script(self.root / "a\\b" / "memboard", self.code_dir, windows=False)
        for bad in ("100%", "with$dollar", "with`tick"):
            with self.assertRaises(install.InstallError, msg=bad):
                install.launcher_script(self.root / bad / "memboard.cmd", self.code_dir, windows=True)
        ok = install.launcher_script(self.root / "Tools (x86) & co!" / "memboard.cmd", self.code_dir, windows=True)
        self.assertIn("Tools (x86) & co!", ok)
        with self.assertRaises(install.InstallError):
            install.launcher_script(self.launcher, self.root / "two\nlines", windows=False)

    def test_in_path_detection_and_notice(self):
        p = self.make_plan()
        self.assertTrue(p.in_path)
        self.assertNotIn("PATH", install.format_plan(p, self.home))

        no_bin = dict(self.env, PATH=os.pathsep.join(["/usr/bin", "/bin"]))
        p = self.make_plan(env=no_bin)
        self.assertFalse(p.in_path)
        text = install.format_plan(p, self.home)
        self.assertIn("PATH", text)
        self.assertIn("full path: ~/.local/bin/memboard", text)
        done = self.apply(p, env=no_bin)
        self.assertTrue(any("PATH" in line for line in done), done)

        with_tilde = dict(self.env, PATH=os.pathsep.join(["/usr/bin", "~/.local/bin"]))
        self.assertTrue(self.make_plan(env=with_tilde).in_path)
        self.assertFalse(self.make_plan(env=dict(self.env, PATH="")).in_path)

    def test_format_plan_uses_short_paths_and_plain_language(self):
        texts = [install.format_plan(self.make_plan(), self.home)]
        self.apply(self.make_plan())
        memory = self.home / "Memboard"
        texts.append(install.format_plan(self.make_plan(current=memory), self.home))
        texts.append(install.format_plan(self.make_plan(current=memory, into="~/other"), self.home))
        self.assertIn("~/Memboard", texts[0])
        self.assertIn("~/.local/bin/memboard", texts[0])
        self.assertIn("~/.local/share/memboard/code", texts[0])
        self.assertIn("Nothing to change.", texts[1])
        self.assertIn("~/other", texts[2])
        self.assertIn("intact", texts[2])
        for text in texts:
            self.assertNotIn(str(self.home), text)
            for jargon in ("manifest", "sha256", "checksum", "hash", "PYTHONPATH", "symlink", "None"):
                self.assertNotIn(jargon, text)


if __name__ == "__main__":
    unittest.main()
