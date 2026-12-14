"""Unit tests for Git and unified sync (`sync.py`) across synthetic memory folders and local bare repos."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import guard, page, proposals, sync

NOW = datetime(2026, 12, 6, 10, 30, 0)

INDEX = """# Index

One line per page.

## Always read

- [[how-we-work]] — Style and language

## Other
"""

HOW_WE_WORK = """---
summary: Style and language
updated: 2026-01-01
authors: [codex]
---

# How We Work

Respond in plain language.
"""


def build_memory(folder: Path) -> Path:
    (folder / "pages").mkdir(parents=True)
    (folder / "MEMORY.md").write_bytes("# How this works\n".encode("utf-8"))
    (folder / "index.md").write_bytes(INDEX.encode("utf-8"))
    (folder / "log.md").write_bytes("# Log\n\nAppend-only.\n".encode("utf-8"))
    (folder / "pages" / "how-we-work.md").write_bytes(HOW_WE_WORK.encode("utf-8"))
    return folder


def read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


@unittest.skipUnless(shutil.which("git"), "git executable required")
class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        cfg = self.root / "gitconfig"
        cfg.write_bytes(b"")
        patcher = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(cfg), "GIT_CONFIG_NOSYSTEM": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.remote = self.root / "shared-remote"
        self.git(self.root, "init", "--bare", "-q", str(self.remote))
        self.git(self.root, "--git-dir=" + str(self.remote), "symbolic-ref", "HEAD", "refs/heads/main")

    def git(self, folder: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false"] + list(args),
            cwd=str(folder),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        return proc.stdout.decode("utf-8")

    def commits(self, memory: Path) -> int:
        return int(self.git(memory, "rev-list", "--count", "HEAD").strip())

    def head(self, memory: Path) -> str:
        return self.git(memory, "rev-parse", "HEAD").strip()

    def run_sync(self, memory: Path, author: str = "codex") -> sync.SyncResult:
        res = sync.sync(memory, author, now=NOW)
        self.assertTrue(res.ok, res.message)
        return res

    def connected(self, name: str = "a") -> Path:
        memory = build_memory(self.root / name)
        self.assertTrue(sync.connect(memory, str(self.remote)).ok)
        self.run_sync(memory)
        return memory

    def clone_mem(self, name: str = "b") -> Path:
        memory = self.root / name
        self.git(self.root, "clone", "-q", str(self.remote), str(memory))
        res = sync.connect(memory, str(self.remote))
        self.assertTrue(res.ok, res.message)
        return memory

    def add_note(self, memory: Path, name: str, author: str, body: str, **extra):
        res = guard.note(memory, name, author, body, now=NOW, **extra)
        self.assertTrue(res.ok, res.message)
        return res

    def assert_no_conflict_markers(self, memory: Path):
        for p in memory.rglob("*"):
            if ".git" in p.relative_to(memory).parts or not p.is_file():
                continue
            text = p.read_bytes().decode("utf-8", errors="replace")
            for marker in ("<<<<<<<", ">>>>>>>"):
                self.assertNotIn(marker, text, str(p))

    def history_pages(self, memory: Path) -> set:
        out = set()
        for line in read_text(memory / "history" / "log.jsonl").splitlines():
            if line.strip():
                out.add(json.loads(line)["page"])
        return out

    def test_prepare_preserves_existing_gitignore_and_attributes(self):
        memory = build_memory(self.root / "a")
        (memory / ".gitignore").write_bytes(b"drafts/\n*.tmp")
        res = sync.prepare(memory)
        self.assertTrue(res.ok, res.message)
        self.assertTrue((memory / ".git").is_dir())
        gitignore = read_text(memory / ".gitignore")
        self.assertTrue(gitignore.startswith("drafts/\n*.tmp\n"), gitignore)
        for line in sync.IGNORE:
            self.assertIn(line, gitignore.splitlines())
        attrs = read_text(memory / ".gitattributes").splitlines()
        for line in sync.ATTRIBUTES:
            self.assertIn(line, attrs)

        before = (read_text(memory / ".gitignore"), read_text(memory / ".gitattributes"))
        self.assertTrue(sync.prepare(memory).ok)
        self.assertEqual((read_text(memory / ".gitignore"), read_text(memory / ".gitattributes")), before)

        st = sync.status(memory)
        self.assertTrue(st["is_repo"])
        self.assertTrue(st["ready"])
        self.assertEqual(st["remote"], "")
        self.assertFalse((memory / "history" / ".lock").exists())

    def test_without_remote_commits_locally_only(self):
        memory = build_memory(self.root / "a")
        log_before = read_text(memory / "log.md")
        res = self.run_sync(memory)
        self.assertIn("on this machine only", res.message)
        self.assertEqual((res.pushed, res.pulled), (0, 0))
        self.assertEqual(self.commits(memory), 1)
        self.assertEqual(sync.status(memory)["uncommitted"], 0)
        self.assertEqual(read_text(memory / "log.md"), log_before)
        self.run_sync(memory)
        self.assertEqual(self.commits(memory), 1)

    def test_initial_push_to_empty_remote(self):
        memory = build_memory(self.root / "a")
        res = sync.connect(memory, str(self.remote))
        self.assertTrue(res.ok, res.message)
        self.assertTrue((self.remote / "HEAD").is_file())
        self.assertEqual(self.git(memory, "config", "--get", "remote.memboard.url").strip(), str(self.remote))

        res = self.run_sync(memory)
        self.assertEqual(res.pushed, 1)
        self.assertEqual(res.pulled, 0)
        self.assertIn("pushed", res.message)
        remote_ref = self.git(memory, "ls-remote", str(self.remote), "refs/heads/main").split()
        self.assertEqual(remote_ref[0], self.head(memory))
        st = sync.status(memory)
        self.assertEqual((st["ahead"], st["behind"]), (0, 0))
        self.assertEqual(st["last_sync"], "2026-12-06 10:30")

    def test_two_machines_adding_different_pages(self):
        a = self.connected("a")
        b = self.clone_mem("b")
        self.add_note(a, "recipes", "codex", "# Recipes\n\nHomemade bread.\n", summary="Bread")
        self.add_note(b, "travel", "claude-code", "# Travel\n\nBy train.\n", summary="Routes")

        self.run_sync(a)
        res_b = self.run_sync(b, "claude-code")
        self.assertEqual(res_b.pulled, 1)
        self.assertEqual(res_b.conflicts, [])
        self.assertEqual(res_b.proposals, [])
        res_a = self.run_sync(a)
        self.assertGreaterEqual(res_a.pulled, 1)

        for memory in (a, b):
            self.assertTrue((memory / "pages" / "recipes.md").is_file(), memory)
            self.assertTrue((memory / "pages" / "travel.md").is_file(), memory)
            names = page.read_index(memory).names()
            self.assertIn("recipes", names)
            self.assertIn("travel", names)
            self.assertIn("how-we-work", names)
            self.assertEqual(sorted(n for n in names if n in ("recipes", "travel")), ["recipes", "travel"])
            self.assertTrue({"recipes", "travel"} <= self.history_pages(memory))
            log_text = read_text(memory / "log.md")
            self.assertIn("note | Recipes", log_text)
            self.assertIn("note | Travel", log_text)
            self.assert_no_conflict_markers(memory)
            self.assertEqual(guard.manual_changes(memory), [])

    def test_append_only_handoffs_merge_without_conflict(self):
        a = self.connected("a")
        b = self.clone_mem("b")

        def append_handoff(mem: Path, eid: str, when: str, author: str, text: str):
            path = mem / "handoffs" / "shop.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            rec = {"id": eid, "when": when, "author": author, "work": "shop", "text": text, "folder": "/tmp/shop"}
            with open(str(path), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

        append_handoff(a, "20261201-100000-0001", "2026-12-01 10:00", "codex", "Next: work from A.")
        self.run_sync(a)
        self.run_sync(b, "claude-code")
        append_handoff(a, "20261202-100000-0002", "2026-12-02 10:00", "codex", "Next: A again.")
        append_handoff(b, "20261203-100000-0003", "2026-12-03 10:00", "claude-code", "Next: work from B.")
        self.run_sync(a)
        res = self.run_sync(b, "claude-code")
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.conflicts, [])
        self.assertEqual(res.proposals, [])
        self.run_sync(a)
        for memory in (a, b):
            entries = [json.loads(l) for l in read_text(memory / "handoffs" / "shop.jsonl").splitlines() if l.strip()]
            self.assertEqual(sorted(e["text"] for e in entries), ["Next: A again.", "Next: work from A.", "Next: work from B."])
            self.assert_no_conflict_markers(memory)

    def test_same_page_edited_on_two_machines_queues_proposal(self):
        a = self.connected("a")
        b = self.clone_mem("b")
        self.add_note(a, "how-we-work", "codex", "# How We Work\n\nRespond concisely and directly.\n")
        self.add_note(b, "how-we-work", "claude-code", "# How We Work\n\nRespond in full sentences.\n")

        self.run_sync(a)
        res = self.run_sync(b, "claude-code")
        self.assertEqual(res.conflicts, ["pages/how-we-work.md"])
        self.assertEqual(len(res.proposals), 1)
        self.assertIn("choose which to keep", res.message)
        self.assert_no_conflict_markers(b)

        self.assertIn("full sentences", read_text(b / "pages" / "how-we-work.md"))
        self.assertIn("concisely and directly", read_text(a / "pages" / "how-we-work.md"))

        prop = proposals.get_proposal(b, res.proposals[0])
        self.assertIsNotNone(prop)
        self.assertEqual(prop.status, proposals.PENDING)
        self.assertEqual(prop.kind, "contradiction")
        self.assertIn("How We Work", prop.title)
        self.assertEqual([o["title"] for o in prop.options], ["Keep this machine's version", "Keep the other machine's version"])
        self.assertIn("full sentences", prop.options[0]["changes"][0]["body"])
        self.assertIn("concisely and directly", prop.options[1]["changes"][0]["body"])
        self.assertEqual(len(prop.conflicts), 2)
        self.assertIn("full sentences", prop.conflicts[0]["says"])
        self.assertIn("concisely and directly", prop.conflicts[1]["says"])
        self.assertEqual(guard.manual_changes(b), [])
        self.assertIn("sync | Sync", read_text(b / "log.md"))

        chosen = proposals.accept(b, prop.id, "owner", now=NOW, option=2)
        self.assertTrue(chosen.ok, chosen.message)
        self.assertIn("concisely and directly", read_text(b / "pages" / "how-we-work.md"))
        self.run_sync(b, "claude-code")
        self.run_sync(a)
        self.assertIn("concisely and directly", read_text(a / "pages" / "how-we-work.md"))
        self.assertEqual(proposals.list_proposals(a, proposals.PENDING), [])
        self.assert_no_conflict_markers(a)

    def test_no_changes_produces_no_new_commits_or_log_entries(self):
        a = self.connected("a")
        b = self.clone_mem("b")
        self.add_note(b, "travel", "claude-code", "# Travel\n\nBy train.\n", summary="Routes")
        self.run_sync(b, "claude-code")
        self.assertEqual(self.run_sync(a).pulled, 1)
        self.assertEqual(self.run_sync(b, "claude-code").pulled, 0)

        heads = (self.head(a), self.head(b))
        logs = (read_text(a / "log.md"), read_text(b / "log.md"))
        for _ in range(2):
            for memory, author in ((a, "codex"), (b, "claude-code")):
                res = self.run_sync(memory, author)
                self.assertEqual((res.pushed, res.pulled), (0, 0), res.message)
                self.assertIn("up to date", res.message)
        self.assertEqual((self.head(a), self.head(b)), heads)
        self.assertEqual((read_text(a / "log.md"), read_text(b / "log.md")), logs)

    def test_unrelated_memories_refuse_to_merge(self):
        self.connected("a")
        other = build_memory(self.root / "other")
        (other / "pages" / "own.md").write_bytes(b"---\nsummary: Own\n---\n\n# Own\n")
        before = {p.relative_to(other).as_posix(): p.read_bytes() for p in other.rglob("*") if p.is_file()}
        self.assertTrue(sync.connect(other, str(self.remote)).ok)
        remote_head = self.git(other, "ls-remote", str(self.remote), "refs/heads/main").split()[0]

        res = sync.sync(other, "codex", now=NOW)
        self.assertFalse(res.ok)
        self.assertIn("created independently", res.message)
        for rel, content in before.items():
            self.assertEqual((other / rel).read_bytes(), content, rel)
        self.assertFalse((other / "pages" / "recipes.md").exists())
        self.assertEqual(self.git(other, "ls-remote", str(self.remote), "refs/heads/main").split()[0], remote_head)

    def test_only_one_replica_connected_at_a_time(self):
        memory = self.connected("a")
        folder = self.root / "in-folder"
        self.assertTrue(sync.connect(memory, str(folder)).ok)
        self.assertEqual(sync.status(memory)["kind"], "folder")
        self.assertEqual(self.git(memory, "remote").strip(), "")
        self.assertTrue((self.remote / "HEAD").is_file())
        self.assertTrue(self.run_sync(memory).ok)
        self.assertEqual(read_text(folder / "pages" / "how-we-work.md"), HOW_WE_WORK)

        self.assertTrue(sync.connect(memory, str(self.remote)).ok)
        st = sync.status(memory)
        self.assertEqual((st["kind"], st["remote"]), ("git", str(self.remote)))
        self.assertEqual(read_text(folder / "pages" / "how-we-work.md"), HOW_WE_WORK)

    def test_leading_hyphen_target_rejected(self):
        memory = build_memory(self.root / "a")
        for target in ("-x", "--upload-pack=touch /tmp/x", "  -u something"):
            res = sync.connect(memory, target)
            self.assertFalse(res.ok, target)
            self.assertIn("hyphen", res.message)
        self.assertFalse((memory / ".git").exists())
        self.assertEqual(sync.status(memory)["remote"], "")

    def test_non_empty_non_replica_folder_rejected(self):
        memory = build_memory(self.root / "a")
        busy = self.root / "busy"
        busy.mkdir()
        (busy / "note.txt").write_bytes(b"hello\n")
        res = sync.connect(memory, str(busy))
        self.assertFalse(res.ok)
        self.assertEqual(read_text(busy / "note.txt"), "hello\n")
        self.assertEqual(sorted(p.name for p in busy.iterdir()), ["note.txt"])
        inside = sync.connect(memory, str(memory / "replica"))
        self.assertFalse(inside.ok)
        self.assertFalse((memory / "replica").exists())

    def test_status_reports_uncommitted_ahead_and_behind(self):
        memory = build_memory(self.root / "a")
        st = sync.status(memory)
        self.assertTrue(st["has_git"])
        self.assertFalse(st["is_repo"])
        self.assertFalse(st["ready"])

        self.assertTrue(sync.connect(memory, str(self.remote)).ok)
        st = sync.status(memory)
        self.assertEqual(st["remote"], str(self.remote))
        self.assertGreater(st["uncommitted"], 0)
        self.assertEqual(st["last_sync"], "")

        self.run_sync(memory)
        st = sync.status(memory)
        self.assertEqual((st["uncommitted"], st["ahead"], st["behind"]), (0, 0, 0))

        self.add_note(memory, "recipes", "codex", "# Recipes\n\nBread.\n", summary="Bread")
        self.assertGreater(sync.status(memory)["uncommitted"], 0)
        saved = sync.sync(memory, "codex", now=NOW)
        self.assertTrue(saved.ok, saved.message)

        other = self.clone_mem("b")
        self.add_note(other, "travel", "claude-code", "# Travel\n\nBy train.\n", summary="Routes")
        self.run_sync(other, "claude-code")
        self.assertEqual(sync.status(memory)["behind"], 0)
        self.git(memory, "fetch", "-q", "memboard")
        self.assertGreaterEqual(sync.status(memory)["behind"], 1)

    def test_disconnect_leaves_files_and_history_intact(self):
        memory = self.connected("a")
        head = self.head(memory)
        res = sync.disconnect(memory)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(sync.status(memory)["remote"], "")
        self.assertEqual(self.head(memory), head)
        self.assertTrue((self.remote / "HEAD").is_file())
        self.assertIn("on this machine only", self.run_sync(memory).message)


class WithoutGitTests(unittest.TestCase):
    def test_folder_sync_works_when_git_is_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory = build_memory(Path(tmp) / "a")
            with mock.patch("memboard.sync.shutil.which", return_value=None):
                res = sync.sync(memory, "codex", now=NOW)
                self.assertTrue(res.ok, res.message)
                self.assertIn("not connected", res.message)
                self.assertFalse(sync.prepare(memory).ok)
                git_res = sync.connect(memory, "https://example.test/memory.git")
                self.assertFalse(git_res.ok)
                self.assertIn("git", git_res.message.lower())
                self.assertIn("folder", git_res.message.lower())
                self.assertFalse(sync.status(memory)["has_git"])
                self.assertTrue(sync.disconnect(memory).ok)

                folder = Path(tmp) / "replica"
                res = sync.connect(memory, str(folder))
                self.assertTrue(res.ok, res.message)
                st = sync.status(memory)
                self.assertEqual((st["kind"], st["remote"], st["reachable"]), ("folder", str(folder), True))
                res = sync.sync(memory, "codex", now=NOW)
                self.assertTrue(res.ok, res.message)
                self.assertEqual(read_text(folder / "pages" / "how-we-work.md"), HOW_WE_WORK)
                self.assertTrue(sync.disconnect(memory).ok)
                self.assertEqual(sync.status(memory)["remote"], "")
                self.assertEqual(read_text(folder / "pages" / "how-we-work.md"), HOW_WE_WORK)
            self.assertFalse((memory / ".git").exists())


if __name__ == "__main__":
    unittest.main()
