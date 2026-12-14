"""Unit tests for Git-free shared folder sync (`folder_sync.py`)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from memboard import folder_sync, guard, layout, proposals

from .test_sync import NOW, build_memory, read_text


class FolderSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.shared = self.root / "shared"

    def run_sync(self, memory: Path, author: str = "codex"):
        res = folder_sync.sync_folder(memory, author, now=NOW)
        self.assertTrue(res.ok, res.message)
        return res

    def connected(self, name: str = "a") -> Path:
        memory = build_memory(self.root / name)
        res = folder_sync.connect(memory, self.shared)
        self.assertTrue(res.ok, res.message)
        self.run_sync(memory)
        return memory

    def pulled(self, name: str = "b") -> Path:
        memory = self.root / name
        res = folder_sync.pull_initial(self.shared, memory)
        self.assertTrue(res.ok, res.message)
        return memory

    def add_note(self, memory: Path, name: str, author: str, body: str, **extra):
        res = guard.note(memory, name, author, body, now=NOW, **extra)
        self.assertTrue(res.ok, res.message)
        return res

    def snap(self, folder: Path) -> dict:
        return folder_sync._digests(folder_sync._files(folder))

    def saved_state(self, memory: Path) -> dict:
        return json.loads(read_text(layout.local_sync_path(memory)))

    def history_entries(self, memory: Path) -> list:
        path = memory / "history" / "log.jsonl"
        return [json.loads(line) for line in read_text(path).splitlines() if line.strip()] if path.is_file() else []

    def test_connect_new_folder_creates_marker(self):
        memory = build_memory(self.root / "a")
        res = folder_sync.connect(memory, self.shared)
        self.assertTrue(res.ok, res.message)
        self.assertIn("Nothing has been pushed or pulled yet", res.message)
        self.assertTrue(folder_sync.is_replica(self.shared))
        self.assertEqual(json.loads(read_text(self.shared / folder_sync.MARKER))["format"], 1)
        self.assertEqual(sorted(p.name for p in self.shared.iterdir()), [folder_sync.MARKER])
        self.assertEqual(folder_sync.target_of(memory), self.shared)
        self.assertEqual(self.saved_state(memory)["base"], {})

    def test_connect_rejects_folder_with_existing_files(self):
        memory = build_memory(self.root / "a")
        other = self.root / "photos"
        other.mkdir()
        (other / "beach.jpg").write_bytes(b"photo")
        res = folder_sync.connect(memory, other)
        self.assertFalse(res.ok)
        self.assertIn("already contains other files", res.message)
        self.assertFalse((other / folder_sync.MARKER).exists())
        self.assertIsNone(folder_sync.target_of(memory))

    def test_connect_rejects_nesting_replica_or_memory(self):
        memory = build_memory(self.root / "a")
        res = folder_sync.connect(memory, memory / "replica")
        self.assertFalse(res.ok)
        self.assertIn("inside the memory", res.message)
        self.assertFalse((memory / "replica").exists())
        res = folder_sync.connect(memory, self.root)
        self.assertFalse(res.ok)
        self.assertIn("cannot be inside the shared folder", res.message)
        self.assertIsNone(folder_sync.target_of(memory))

    def test_reconnecting_to_same_folder_keeps_base_and_disconnect_preserves_files(self):
        memory = self.connected()
        before = self.saved_state(memory)
        self.assertTrue(before["base"])
        self.assertEqual(before["last_sync"], "2026-12-06 10:30")
        self.assertTrue(folder_sync.connect(memory, self.shared).ok)
        self.assertEqual(self.saved_state(memory), before)

        other = self.root / "other"
        self.assertTrue(folder_sync.connect(memory, other).ok)
        after = self.saved_state(memory)
        self.assertEqual((after["base"], after["last_sync"]), ({}, ""))

        res = folder_sync.disconnect(memory)
        self.assertTrue(res.ok, res.message)
        self.assertIn("no longer shared", res.message)
        self.assertIsNone(folder_sync.target_of(memory))
        self.assertTrue((other / folder_sync.MARKER).is_file())
        self.assertTrue((self.shared / "pages" / "how-we-work.md").is_file())
        self.assertIn("not connected", folder_sync.disconnect(memory).message)

    def test_sync_when_not_connected_is_noop(self):
        memory = build_memory(self.root / "a")
        before = self.snap(memory)
        res = self.run_sync(memory)
        self.assertIn("not connected", res.message)
        self.assertEqual(self.snap(memory), before)

    def test_first_sync_uploads_all_files_excluding_local_state(self):
        memory = build_memory(self.root / "a")
        self.assertTrue(folder_sync.connect(memory, self.shared).ok)
        res = self.run_sync(memory)
        self.assertGreaterEqual(res.pushed, 1)
        self.assertEqual(res.pulled, 0)
        self.assertIn("pushed", res.message)

        self.assertEqual(self.snap(self.shared), self.snap(memory))
        self.assertIn("pages/how-we-work.md", self.snap(self.shared))
        self.assertIn("MEMORY.md", self.snap(self.shared))
        self.assertFalse((self.shared / layout.LOCAL_DIR).exists())
        self.assertFalse((self.shared / "history" / ".lock").exists())
        self.assertTrue(layout.local_sync_path(memory).is_file())
        self.assertFalse((memory / folder_sync.MARKER).exists())
        self.assertEqual(self.saved_state(memory)["base"], self.snap(memory))

        res = self.run_sync(memory)
        self.assertIn("already up to date", res.message)
        self.assertEqual((res.pushed, res.pulled), (0, 0))

    def test_pages_sync_bidirectionally_between_a_and_b(self):
        a = self.connected("a")
        b = self.pulled("b")
        self.add_note(a, "recipes", "codex", "# Recipes\n\nBread.\n", summary="Bread")
        res = self.run_sync(a)
        self.assertEqual((res.pushed, res.pulled), (1, 0))

        res = self.run_sync(b, "claude-code")
        self.assertEqual(res.pulled, 1)
        self.assertEqual((res.conflicts, res.proposals), ([], []))
        self.assertIn("pulled", res.message)
        self.assertEqual(read_text(b / "pages" / "recipes.md"), read_text(a / "pages" / "recipes.md"))
        self.assertIn("[[recipes]]", read_text(b / "index.md"))
        self.assertIn("recipes", {e["page"] for e in self.history_entries(b)})

        self.add_note(b, "travel", "claude-code", "# Travel\n\nBy train.\n", summary="Routes")
        self.run_sync(b, "claude-code")
        res = self.run_sync(a)
        self.assertGreaterEqual(res.pulled, 1)
        self.assertEqual(read_text(a / "pages" / "travel.md"), read_text(b / "pages" / "travel.md"))
        self.assertIn("[[travel]]", read_text(a / "index.md"))
        self.assertIn("[[recipes]]", read_text(a / "index.md"))

    def test_conflicting_page_keeps_local_and_queues_proposal(self):
        a = self.connected("a")
        self.add_note(a, "price", "codex", "# Price\n\nCosts 10.\n", summary="Cost")
        self.run_sync(a)
        b = self.pulled("b")

        self.add_note(a, "price", "codex", "# Price\n\nCosts 12.\n")
        txt_a = read_text(a / "pages" / "price.md")
        self.add_note(b, "price", "claude-code", "# Price\n\nCosts 15.\n")
        txt_b = read_text(b / "pages" / "price.md")

        self.run_sync(a)
        res_b = self.run_sync(b, "claude-code")
        self.assertEqual(res_b.conflicts, ["pages/price.md"])
        self.assertEqual(len(res_b.proposals), 1)
        self.assertIn("kept this machine's version", res_b.message)
        self.assertEqual(read_text(b / "pages" / "price.md"), txt_b)
        self.assertEqual(read_text(b / "history" / "objects" / guard.digest(txt_a)), txt_a)
        pending = proposals.list_proposals(b, proposals.PENDING)
        self.assertEqual([p.id for p in pending], res_b.proposals)
        self.assertEqual(len(pending[0].options), 2)

        self.run_sync(a)
        self.assertEqual(read_text(a / "pages" / "price.md"), txt_b)
        for mem in (a, b):
            for txt in (txt_a, txt_b):
                self.assertEqual(read_text(mem / "history" / "objects" / guard.digest(txt)), txt)
        self.assertEqual([p.id for p in proposals.list_proposals(a, proposals.PENDING)], res_b.proposals)

        res = self.run_sync(b, "claude-code")
        self.assertEqual(res.proposals, [])
        self.assertEqual(len(proposals.list_proposals(b, proposals.PENDING)), 1)

    def test_log_and_history_merge_idempotently(self):
        a = self.connected("a")
        b = self.pulled("b")
        self.add_note(a, "from-a", "codex", "# From A\n\nOne.\n", summary="From A")
        self.add_note(b, "from-b", "claude-code", "# From B\n\nTwo.\n", summary="From B")

        self.run_sync(a)
        self.run_sync(b, "claude-code")
        self.run_sync(a)
        res = self.run_sync(b, "claude-code")
        self.assertIn("already up to date", res.message)

        for mem in (a, b):
            log_text = read_text(mem / "log.md")
            self.assertEqual(log_text.count("| From A\n"), 1, mem)
            self.assertEqual(log_text.count("| From B\n"), 1, mem)
            self.assertEqual(log_text.count("Append-only."), 1, mem)
            entries = self.history_entries(mem)
            for name in ("from-a", "from-b"):
                self.assertEqual(sum(1 for e in entries if e["page"] == name and e["action"] == "note"), 1)
        self.assertEqual(read_text(a / "log.md"), read_text(b / "log.md"))
        self.assertEqual(read_text(a / "history" / "log.jsonl"), read_text(b / "history" / "log.jsonl"))

    def test_undone_page_is_removed_across_replicas(self):
        a = self.connected("a")
        noted = self.add_note(a, "draft", "codex", "# Draft\n\nLoose idea.\n", summary="Idea")
        text = read_text(a / "pages" / "draft.md")
        self.run_sync(a)
        b = self.pulled("b")
        self.assertTrue((b / "pages" / "draft.md").is_file())

        reverted = guard.undo(a, noted.id, "codex", now=NOW)
        self.assertTrue(reverted.ok, reverted.message)
        self.run_sync(a)
        self.assertFalse((self.shared / "pages" / "draft.md").exists())

        res = self.run_sync(b, "claude-code")
        self.assertGreaterEqual(res.pulled, 1)
        self.assertFalse((b / "pages" / "draft.md").exists())
        self.assertNotIn("[[draft]]", read_text(b / "index.md"))
        for folder in (a, b, self.shared):
            self.assertEqual(read_text(folder / "history" / "objects" / guard.digest(text)), text)

    def test_unmounted_shared_folder_never_creates_or_touches_local(self):
        a = self.connected("a")
        self.add_note(a, "new-page", "codex", "# New\n\nSomething.\n", summary="Something")
        before, saved = self.snap(a), read_text(layout.local_sync_path(a))
        self.shared.rename(self.root / "shared-offline")

        res = folder_sync.sync_folder(a, "codex", now=NOW)
        self.assertFalse(res.ok)
        self.assertIn("Could not reach the shared folder", res.message)
        self.assertIn("safely saved on this machine", res.message)
        self.assertFalse(self.shared.exists())
        self.assertEqual(self.snap(a), before)
        self.assertEqual(read_text(layout.local_sync_path(a)), saved)

    def test_unrelated_memories_cannot_merge(self):
        a = self.connected("a")
        self.add_note(a, "from-a", "codex", "# From A\n\nOne.\n", summary="From A")
        self.run_sync(a)

        x = build_memory(self.root / "x")
        self.add_note(x, "from-x", "codex", "# From X\n\nOther.\n", summary="From X")
        self.assertTrue(folder_sync.connect(x, self.shared).ok)
        before_x, before_shared = self.snap(x), self.snap(self.shared)
        res = folder_sync.sync_folder(x, "codex", now=NOW)
        self.assertFalse(res.ok)
        self.assertIn("created independently", res.message)
        self.assertIn("memboard install --from", res.message)
        self.assertEqual(self.snap(x), before_x)
        self.assertEqual(self.snap(self.shared), before_shared)

    def test_icloud_placeholder_aborts_sync(self):
        a = self.connected("a")
        (self.shared / "pages" / ".recipes.md.icloud").write_bytes(b"")
        self.add_note(a, "new-page", "codex", "# New\n\nSomething.\n", summary="Something")
        before_a, before_shared = self.snap(a), self.snap(self.shared)
        res = folder_sync.sync_folder(a, "codex", now=NOW)
        self.assertFalse(res.ok)
        self.assertIn("still downloading", res.message)
        self.assertEqual(self.snap(a), before_a)
        self.assertEqual(self.snap(self.shared), before_shared)

    def test_mid_sync_io_error_preserves_state_and_resumes_cleanly(self):
        a = self.connected("a")
        self.add_note(a, "one", "codex", "# One\n\nFirst.\n", summary="One")
        self.add_note(a, "two", "codex", "# Two\n\nSecond.\n", summary="Two")
        before, saved = self.snap(a), read_text(layout.local_sync_path(a))
        orig_upload = folder_sync._upload_file
        calls = []

        def fail_second(folder, rel, data):
            calls.append(rel)
            if len(calls) == 2:
                raise OSError("drive disconnected")
            orig_upload(folder, rel, data)

        with mock.patch.object(folder_sync, "_upload_file", fail_second):
            res = folder_sync.sync_folder(a, "codex", now=NOW)
        self.assertFalse(res.ok)
        self.assertIn("OSError", res.message)
        self.assertIn("Nothing was lost", res.message)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.snap(a), before)
        self.assertEqual(read_text(layout.local_sync_path(a)), saved)

        self.run_sync(a)
        self.assertEqual(self.snap(self.shared), self.snap(a))
        b = self.pulled("b")
        for name in ("one", "two"):
            self.assertEqual(read_text(b / "pages" / (name + ".md")), read_text(a / "pages" / (name + ".md")))
        self.assertIn("already up to date", self.run_sync(a).message)

    def test_subsequent_syncs_converge_to_zero_diff(self):
        a = self.connected("a")
        b = self.pulled("b")
        self.add_note(a, "recipes", "codex", "# Recipes\n\nBread.\n", summary="Bread")
        self.add_note(b, "travel", "claude-code", "# Travel\n\nBy train.\n", summary="Routes")
        for _ in range(2):
            self.run_sync(a)
            self.run_sync(b, "claude-code")
        for mem, author in ((a, "codex"), (b, "claude-code")):
            res = self.run_sync(mem, author)
            self.assertIn("already up to date", res.message)
            self.assertEqual((res.pushed, res.pulled), (0, 0))
            st = folder_sync.status(mem)
            self.assertEqual((st["ahead"], st["behind"]), (0, 0))
        self.assertEqual(self.snap(a), self.snap(self.shared))
        self.assertEqual(self.snap(b), self.snap(self.shared))

    def test_binary_conflict_keeps_both_versions_side_by_side(self):
        a = self.connected("a")
        (a / "assets").mkdir()
        (a / "assets" / "photo.bin").write_bytes(b"\xff\x00initial")
        self.run_sync(a)
        b = self.pulled("b")
        from_a, from_b = b"\xff\x00versionA", b"\xff\x00versionB"
        (a / "assets" / "photo.bin").write_bytes(from_a)
        (b / "assets" / "photo.bin").write_bytes(from_b)

        self.run_sync(a)
        res = self.run_sync(b, "claude-code")
        self.assertEqual(res.conflicts, ["assets/photo.bin"])
        self.assertIn("saved the other version alongside", res.message)
        alt_name = "photo.other-machine-%s.bin" % folder_sync._sha256(from_a)[:8]
        self.assertIn(alt_name, res.message)
        for folder in (b, self.shared):
            self.assertEqual((folder / "assets" / "photo.bin").read_bytes(), from_b)
            self.assertEqual((folder / "assets" / alt_name).read_bytes(), from_a)

        self.run_sync(a)
        self.assertEqual((a / "assets" / "photo.bin").read_bytes(), from_b)
        self.assertEqual((a / "assets" / alt_name).read_bytes(), from_a)
        self.assertIn("already up to date", self.run_sync(b, "claude-code").message)

    def test_resolved_proposal_beats_stale_pending_copy(self):
        a = self.connected("a")
        self.add_note(a, "price", "codex", "# Price\n\nCosts 10.\n", summary="Cost")
        self.run_sync(a)
        b = self.pulled("b")
        self.add_note(a, "price", "codex", "# Price\n\nCosts 12.\n")
        self.add_note(b, "price", "claude-code", "# Price\n\nCosts 15.\n")
        self.run_sync(a)
        prop_id = self.run_sync(b, "claude-code").proposals[0]
        self.run_sync(a)
        self.assertEqual([p.id for p in proposals.list_proposals(a, proposals.PENDING)], [prop_id])

        rejected = proposals.reject(a, prop_id, "owner", now=NOW)
        self.assertTrue(rejected.ok, rejected.message)
        prop_file = layout.proposals_dir(b) / (prop_id + ".json")
        prop_file.write_bytes(prop_file.read_bytes() + b"\n")
        self.run_sync(a)
        self.run_sync(b, "claude-code")
        self.assertEqual(proposals.list_proposals(b, proposals.PENDING), [])
        self.assertEqual(proposals.get_proposal(b, prop_id).status, proposals.REJECTED)
        self.assertEqual(read_text(b / "pages" / "price.md"), read_text(a / "pages" / "price.md"))

    def test_concurrent_replica_modification_aborts_overwrite_and_merges_next_pass(self):
        a = self.connected("a")
        self.add_note(a, "price", "codex", "# Price\n\nCosts 10.\n", summary="Cost")
        self.run_sync(a)
        initial_sha = folder_sync._sha256((a / "pages" / "price.md").read_bytes())
        self.add_note(a, "price", "codex", "# Price\n\nCosts 12.\n")
        txt_a = read_text(a / "pages" / "price.md")
        from_other = txt_a.replace("Costs 12.", "Costs 15.")
        orig_check = folder_sync._unchanged_on_replica

        def raced_check(folder, rel, expected):
            if rel == "pages/price.md":
                (folder / "pages" / "price.md").write_bytes(from_other.encode("utf-8"))
            return orig_check(folder, rel, expected)

        with mock.patch.object(folder_sync, "_unchanged_on_replica", raced_check):
            res = self.run_sync(a)
        self.assertIn("at the same time", res.message)
        self.assertEqual(read_text(self.shared / "pages" / "price.md"), from_other)
        self.assertEqual(read_text(a / "pages" / "price.md"), txt_a)
        self.assertEqual(self.saved_state(a)["base"]["pages/price.md"], initial_sha)

        res = self.run_sync(a)
        self.assertEqual(res.conflicts, ["pages/price.md"])
        self.assertEqual(len(res.proposals), 1)
        self.assertEqual(read_text(a / "pages" / "price.md"), txt_a)
        self.assertEqual(read_text(a / "history" / "objects" / guard.digest(from_other)), from_other)
        self.assertEqual(self.snap(a), self.snap(self.shared))

    def test_overwritten_local_page_archived_in_history_objects(self):
        a = self.connected("a")
        hand_a = "# Notes\n\nWritten manually on A.\n"
        (a / "pages" / "notes.md").write_bytes(hand_a.encode("utf-8"))
        self.run_sync(a)
        b = self.pulled("b")
        hand_b = "# Notes\n\nEdited manually on B.\n"
        (b / "pages" / "notes.md").write_bytes(hand_b.encode("utf-8"))
        self.run_sync(b, "claude-code")

        self.run_sync(a)
        self.assertEqual(read_text(a / "pages" / "notes.md"), hand_b)
        self.assertEqual(read_text(a / "history" / "objects" / guard.digest(hand_a)), hand_a)

    def test_status_reports_ahead_behind_and_unmounted(self):
        memory = build_memory(self.root / "a")
        self.assertEqual(
            folder_sync.status(memory),
            {"kind": "folder", "remote": "", "reachable": False, "ahead": 0, "behind": 0, "last_sync": ""},
        )
        self.assertTrue(folder_sync.connect(memory, self.shared).ok)
        st = folder_sync.status(memory)
        self.assertTrue(st["reachable"])
        self.assertGreaterEqual(st["ahead"], 1)
        self.assertEqual(st["behind"], 0)

        self.run_sync(memory)
        st = folder_sync.status(memory)
        self.assertEqual(st["remote"], str(self.shared))
        self.assertEqual((st["ahead"], st["behind"]), (0, 0))
        self.assertEqual(st["last_sync"], "2026-12-06 10:30")

        b = self.pulled("b")
        self.add_note(memory, "new-page", "codex", "# New\n\nSomething.\n", summary="Something")
        st = folder_sync.status(memory)
        self.assertEqual((st["ahead"], st["behind"]), (1, 0))
        self.run_sync(memory)
        st = folder_sync.status(b)
        self.assertEqual((st["ahead"], st["behind"]), (0, 1))

        draft = self.add_note(memory, "draft", "codex", "# Draft\n\nIdea.\n", summary="Idea")
        self.run_sync(memory)
        self.run_sync(b, "claude-code")
        self.run_sync(memory)
        self.assertTrue(guard.undo(memory, draft.id, "codex", now=NOW).ok)
        self.run_sync(memory)
        st = folder_sync.status(b)
        self.assertEqual(st["ahead"], 0)
        self.assertGreaterEqual(st["behind"], 1)

        self.shared.rename(self.root / "shared-offline")
        st = folder_sync.status(b)
        self.assertFalse(st["reachable"])
        self.assertEqual(st["remote"], str(self.shared))
        self.assertEqual((st["ahead"], st["behind"]), (0, 0))

    def test_pull_initial_into_empty_or_nonempty_folders(self):
        a = self.connected("a")
        b = self.pulled("b")
        self.assertEqual(self.snap(b), self.snap(a))
        self.assertEqual(folder_sync.target_of(b), self.shared)
        st = folder_sync.status(b)
        self.assertEqual((st["ahead"], st["behind"]), (0, 0))
        self.assertIn("already up to date", self.run_sync(b, "claude-code").message)

        c = self.root / "c"
        c.mkdir()
        (c / "note.txt").write_bytes(b"mine")
        res = folder_sync.pull_initial(self.shared, c)
        self.assertFalse(res.ok)
        self.assertIn("already contains files", res.message)
        self.assertEqual(sorted(p.name for p in c.iterdir()), ["note.txt"])

        res = folder_sync.pull_initial(self.root / "not-a-replica", self.root / "d")
        self.assertFalse(res.ok)
        self.assertFalse((self.root / "d").exists())


if __name__ == "__main__":
    unittest.main()
