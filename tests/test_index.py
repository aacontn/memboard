"""Tests for the disposable per-host SQLite search index."""
import os
import shlex
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from memboard import config, index

PAGES = {
    "quotes": (
        "How quotes are prepared",
        "# Quotes\n\nA quote is valid for ten days. Sent to [[clients]].\n",
    ),
    "clients": ("Active client list", "# Clients\n\nDirectory of active clients.\n"),
    "inbox": (
        "Where team email arrives",
        "# Studio Inbox\n\nEmail arrives at the shared mailbox. Quotes leave from here.\n",
    ),
    "backups": ("What is backed up and where", "# Backups\n\nEverything syncs to cloud storage nightly.\n"),
}

MODEL_SCRIPT = '''import io, json, re, sys
GROUPS = [("dog", "canine", "pet", "cat"), ("car", "auto", "vehicle", "truck")]
stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8")
lines = [l for l in stdin.read().splitlines() if l.strip()]
with open(sys.argv[1], "a", encoding="utf-8") as logf:
    logf.write("%d\\n" % len(lines))
for line in lines:
    item = json.loads(line)
    words = re.findall(r"\\w+", item["text"].lower())
    vector = [sum(1 for w in words if w in group) for group in GROUPS]
    sys.stdout.write(json.dumps({"id": item["id"], "vector": vector}) + "\\n")
'''


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.memory = root / "memory"
        self.home = root / "home"
        (self.memory / "pages").mkdir(parents=True)
        self.home.mkdir()
        (self.memory / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        for name, (summary, body) in PAGES.items():
            self.write_page(name, summary, body)

    def tearDown(self):
        self.tmp.cleanup()

    def write_page(self, name, summary, body):
        fpath = self.memory / "pages" / (name + ".md")
        fpath.write_text(
            "---\nsummary: %s\nupdated: 2026-12-06\nauthors: [codex]\n---\n\n%s" % (summary, body),
            encoding="utf-8",
        )
        return fpath

    def refresh(self):
        return index.refresh(self.memory, self.home, {})

    def names(self, q, limit=10):
        return [h.name for h in index.query(self.memory, q, limit, self.home, {})]

    def db_path(self):
        return index.index_db_path(self.memory, self.home, {})

    def memory_tree(self):
        return sorted(str(p.relative_to(self.memory)) for p in self.memory.rglob("*"))

    def test_index_lives_outside_memory_folder(self):
        before = self.memory_tree()
        res = self.refresh()
        self.assertEqual((res["indexed"], res["removed"], res["pages"]), (4, 0, 4))
        db = self.db_path()
        self.assertTrue(db.is_file())
        self.assertEqual(db.parent, self.home / ".config" / "memboard" / "indices")
        self.assertRegex(db.name, r"^[0-9a-f]{16}\.sqlite$")
        self.assertNotIn(self.memory, db.parents)
        self.assertEqual(self.memory_tree(), before)

    def test_reindexes_only_modified_pages(self):
        self.refresh()
        self.assertEqual(self.refresh()["indexed"], 0)
        fpath = self.write_page("backups", "Backup schedule", "# Backups\n\nArchive goes to object storage weekly.\n")
        mtime = fpath.stat().st_mtime + 10
        os.utime(str(fpath), (mtime, mtime))
        (self.memory / "pages" / "inbox.md").unlink()
        (self.memory / "pages" / "folder.md").mkdir()
        res = self.refresh()
        self.assertEqual((res["indexed"], res["removed"], res["pages"]), (1, 1, 3))
        self.assertEqual(self.names("weekly"), ["backups"])
        self.assertEqual(self.names("nightly"), [])
        self.assertEqual(self.names("mailbox"), [])

    def test_accents_and_case_ignored(self):
        self.write_page("cafe", "Resumen de café", "# Café\n\nBebida común de la mañana.\n")
        self.refresh()
        for q in ("cafe", "CAFÉ", "Café"):
            self.assertEqual(self.names(q)[0], "cafe", q)
        self.assertEqual(self.names("COMUN"), ["cafe"])

    def test_prefix_matching(self):
        self.refresh()
        self.assertEqual(self.names("quot")[0], "quotes")
        self.assertEqual(self.names("backu"), ["backups"])

    def test_typo_fallback_via_trigrams(self):
        self.refresh()
        hits = index.query(self.memory, "quotess", 10, self.home, {})
        self.assertTrue(hits)
        self.assertEqual(hits[0].name, "quotes")
        self.assertEqual(hits[0].via, ["similar"])
        self.assertEqual(self.names("xqzwv"), [])

    def test_malformed_fts_queries_do_not_crash(self):
        self.refresh()
        for q in (
            '"', '""', 'inb"ox', "(inbox", "inbox)", "*", "in*", "inbox AND", "AND",
            "NEAR(inbox clients)", "inbox NEAR clients", "NOT inbox", "-inbox", "name:inbox",
            "^inbox", "'", "inbox OR", "{inbox}", "inbox + clients",
        ):
            self.assertIsInstance(index.query(self.memory, q, 10, self.home, {}), list, q)
        self.assertIn("inbox", self.names("(inbox)"))
        self.assertEqual(self.names("the and"), [])

    def test_corrupt_index_rebuilds_cleanly(self):
        self.refresh()
        self.db_path().write_bytes(b"not a valid sqlite database " * 200)
        with self.assertRaises(index.NoIndex):
            index.query(self.memory, "inbox", 10, self.home, {})
        res = self.refresh()
        self.assertEqual(res["indexed"], 4)
        self.assertIn("inbox", self.names("inbox"))

    def test_stale_schema_version_rebuilds(self):
        self.refresh()
        conn = sqlite3.connect(str(self.db_path()))
        try:
            conn.execute("UPDATE meta SET value = 'old' WHERE key = 'version'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(self.refresh()["indexed"], 4)

    def test_title_outranks_body(self):
        self.write_page("dimensions", "Window dimensions", "# Windows\n\nWidth and height of each frame.\n")
        self.write_page("renovation", "House renovation", "# Renovation\n\nThe windows arrive on Monday.\n")
        self.refresh()
        self.assertEqual(self.names("windows"), ["dimensions", "renovation"])

    def write_with_aliases(self, name, aliases, summary, body):
        fpath = self.memory / "pages" / (name + ".md")
        fpath.write_text(
            "---\nsummary: %s\nupdated: 2026-12-06\nauthors: [codex]\naliases: [%s]\n---\n\n%s"
            % (summary, aliases, body),
            encoding="utf-8",
        )
        return fpath

    def test_aliases_match_like_title(self):
        self.write_with_aliases("nora", "Nonny, spouse, NoraLee", "Who she is", "# Nora\n\nLikes green tea.\n")
        self.write_page("guests", "Who visits", "# Guests\n\nnonny visits Monday; spouse arrives Tuesday. nonny nonny.\n")
        self.refresh()
        for q in ("nonny", "NONNY", "Nónny", "spouse", "noralee"):
            self.assertEqual(self.names(q)[0], "nora", q)
        hits = index.query(self.memory, "noralie", 10, self.home, {})
        if hits:
            self.assertEqual((hits[0].name, hits[0].via), ("nora", ["similar"]))

    def test_pre_alias_v1_index_rebuilds(self):
        self.write_with_aliases("nora", "Nonny", "Who she is", "# Nora\n\nLikes green tea.\n")
        db = self.db_path()
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                "CREATE TABLE pages (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
                "size INTEGER NOT NULL, mtime INTEGER NOT NULL, title TEXT NOT NULL, "
                "summary TEXT NOT NULL, links TEXT NOT NULL)"
            )
            conn.execute("CREATE VIRTUAL TABLE text USING fts5(name, title, summary, places, body)")
            for num, fpath in enumerate(sorted((self.memory / "pages").glob("*.md")), 1):
                st = fpath.stat()
                conn.execute(
                    "INSERT INTO pages VALUES (?, ?, ?, ?, '', '', '[]')",
                    (num, fpath.stem, st.st_size, st.st_mtime_ns),
                )
                conn.execute(
                    "INSERT INTO text (rowid, name, title, summary, places, body) VALUES (?, ?, '', '', '', '')",
                    (num, fpath.stem),
                )
            conn.executemany(
                "INSERT INTO meta VALUES (?, ?)",
                [("version", "1"), ("trigrams", "0"), ("memory", str(self.memory))],
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(index.NoIndex):
            index.query(self.memory, "nonny", 10, self.home, {})
        self.assertEqual(self.refresh()["indexed"], 5)
        self.assertEqual(self.names("nonny"), ["nora"])

    def test_before_only_matches_rank_last(self):
        self.write_page(
            "storage", "Where files lived",
            "# Storage\n\nEverything moved to SSD.\n\n## Before\n\n- Until 2026-11-30: cloud cloud cloud.\n",
        )
        self.refresh()
        hits = index.query(self.memory, "cloud", 10, self.home, {})
        self.assertEqual([(h.name, h.current) for h in hits], [("backups", True), ("storage", False)])
        hits = index.query(self.memory, "ssd cloud", 10, self.home, {})
        self.assertEqual([(h.name, h.current) for h in hits], [("storage", True)])
        self.assertNotIn("storage", self.names("before"))

    def test_old_v2_index_upgrades_to_v3(self):
        self.refresh()
        conn = sqlite3.connect(str(self.db_path()))
        try:
            conn.execute("UPDATE meta SET value = '2' WHERE key = 'version'")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(index.NoIndex):
            index.query(self.memory, "inbox", 10, self.home, {})
        self.assertEqual(self.refresh()["indexed"], 4)
        self.assertEqual(index.VERSION, "3")

    def test_link_boost_favors_linked_match(self):
        self.refresh()
        hits = index.query(self.memory, "clients", 10, self.home, {})
        self.assertEqual(hits[0].name, "clients")

    def test_clear_and_status(self):
        self.assertFalse(index.status(self.memory, self.home, {})["exists"])
        self.refresh()
        st = index.status(self.memory, self.home, {})
        self.assertTrue(st["exists"])
        self.assertEqual(st["pages"], 4)
        self.assertGreater(st["bytes"], 0)
        self.assertFalse(st["vectors"])
        self.assertTrue(st["updated_at"])
        self.assertTrue(index.clear(self.memory, self.home, {}))
        self.assertFalse(self.db_path().exists())
        self.assertFalse(index.clear(self.memory, self.home, {}))
        with self.assertRaises(index.NoIndex):
            index.query(self.memory, "inbox", 10, self.home, {})

    def test_empty_pages_folder(self):
        for f in (self.memory / "pages").iterdir():
            f.unlink()
        self.assertEqual(self.refresh()["pages"], 0)
        self.assertEqual(self.names("inbox"), [])

    def test_semantic_search_with_mock_embedder(self):
        model_file = self.root / "model.py"
        model_file.write_text(MODEL_SCRIPT, encoding="utf-8")
        calls_log = self.root / "calls.txt"
        cmd = " ".join(shlex.quote(str(p)) for p in (sys.executable, model_file, calls_log))
        ok, msg = config.set_value(self.memory, "search.command", cmd, home=self.home, env={})
        self.assertTrue(ok, msg)
        self.write_page("animals", "Family companions", "# Animals\n\nThe canine sleeps inside and the cat outside.\n")
        self.write_page("garage", "What is in the garage", "# Garage\n\nRed auto and old truck.\n")
        res = self.refresh()
        self.assertEqual(res["vectors"], 6)
        self.assertTrue(index.status(self.memory, self.home, {})["vectors"])
        hits = index.query(self.memory, "pet", 10, self.home, {})
        self.assertEqual(hits[0].name, "animals")
        self.assertEqual(hits[0].via, ["semantic"])
        self.assertEqual(self.names("vehicle")[0], "garage")

        fpath = self.write_page("garage", "Garage contents", "# Garage\n\nOnly the auto.\n")
        mtime = fpath.stat().st_mtime + 10
        os.utime(str(fpath), (mtime, mtime))
        self.assertEqual(self.refresh()["vectors"], 1)
        self.assertEqual(calls_log.read_text(encoding="utf-8").splitlines()[-1], "1")
        self.assertEqual(self.names("dog cat")[0], "animals")

    def test_failing_embedder_falls_back_gracefully(self):
        ok, msg = config.set_value(self.memory, "search.command", "nonexistent-embedder-xyz", home=self.home, env={})
        self.assertTrue(ok, msg)
        self.assertEqual(self.refresh()["vectors"], 0)
        self.assertEqual(self.names("inbox")[0], "inbox")


if __name__ == "__main__":
    unittest.main()
