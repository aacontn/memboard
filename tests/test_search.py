"""Tests for keyword + index + temporal search across a memory folder."""
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from memboard import index
from memboard import search as search_mod
from memboard.search import SearchResult, _scan_search, query_words, search

PAGES = {
    "quotes": (
        "How quotes are built and how long they last",
        "# Quotes\n\nA quote is valid for ten days.\nSent by email to the client.\n",
    ),
    "team-email": (
        "Where team email lands and who reads it",
        "# Team Email\n\nEmail arrives at the shared mailbox.\n",
    ),
    "disks": ("What each disk stores", "# Disks\n\nEvery backup goes to Drive.\n"),
    "cloud-backup": ("Where copies live", "# Copies\n\nEverything goes to Drive.\n"),
}


class SearchTests(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("MEMBOARD_NO_INDEX", None)
        os.environ.pop("MEMBOARD_SIN_INDICE", None)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.memory = root / "memory"
        self.home = root / "home"
        (self.memory / "pages").mkdir(parents=True)
        self.home.mkdir()
        (self.memory / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")
        for name, (summary, body) in PAGES.items():
            (self.memory / "pages" / (name + ".md")).write_text(
                "---\nsummary: %s\nupdated: 2026-12-06\nauthors: [codex]\n---\n\n%s" % (summary, body),
                encoding="utf-8",
            )

    def tearDown(self):
        self.tmp.cleanup()

    def search(self, q, limit=10):
        return search(self.memory, q, limit, home=self.home, env={})

    def names(self, q):
        return [r.page for r in self.search(q)]

    def test_case_accent_and_prefix_matching(self):
        for q in ("quote", "QUOTE", "quot"):
            self.assertEqual(self.names(q), ["quotes"], q)
        hit = self.search("quot")[0]
        self.assertEqual(hit.title, "Quotes")
        self.assertEqual(hit.summary, "How quotes are built and how long they last")
        self.assertEqual(_scan_search(self.memory, "quot")[0].score, 12)

    def test_ranks_by_score(self):
        hits = self.search("email")
        self.assertEqual([h.page for h in hits], ["team-email", "quotes"])
        self.assertGreater(hits[0].score, hits[1].score)
        scanned = _scan_search(self.memory, "email")
        self.assertEqual([h.score for h in scanned], [12, 1])

    def test_all_terms_rank_before_partial_matches(self):
        self.assertEqual(self.names("email client"), ["quotes"])
        found = self.names("email backup")
        self.assertEqual(found[:2], ["team-email", "cloud-backup"])
        self.assertEqual(sorted(found[2:]), ["disks", "quotes"])
        scanned = _scan_search(self.memory, "email backup")
        self.assertEqual([h.page for h in scanned], ["team-email", "cloud-backup", "disks", "quotes"])

    def test_snippet_selection(self):
        hit = self.search("quote days")[0]
        self.assertEqual(hit.snippet, "A quote is valid for ten days.")
        self.assertEqual(self.search("cloud")[0].snippet, "Where copies live")

    def test_snippet_capped_and_whitespace_collapsed(self):
        long_line = "word   " + "x" * 300
        (self.memory / "pages" / "long-page.md").write_text(
            "---\nsummary: r\n---\n\n# Long\n\n%s\n" % long_line, encoding="utf-8"
        )
        snippet = self.search("word")[0].snippet
        self.assertEqual(len(snippet), 200)
        self.assertTrue(snippet.startswith("word x"))

    def write_nora(self):
        (self.memory / "pages" / "nora.md").write_text(
            "---\nsummary: Who she is\nupdated: 2026-12-07\nauthors: [codex]\n"
            "aliases: [Nonny, my spouse]\n---\n\n# Nora\n\nLikes green tea.\nBirthday is in March.\n",
            encoding="utf-8",
        )
        (self.memory / "pages" / "guests.md").write_text(
            "---\nsummary: Who visits\n---\n\n# Guests\n\nnonny visits Monday. nonny brings bread.\n",
            encoding="utf-8",
        )

    def test_alias_search_with_and_without_index(self):
        self.write_nora()
        for env in ({}, {"MEMBOARD_NO_INDEX": "1"}):
            for q in ("nonny", "NONNY", "Nonný", "Spouse", "my spouse"):
                hits = search(self.memory, q, home=self.home, env=env)
                self.assertEqual(hits[0].page, "nora", (q, env))
        scanned = {h.page: h.score for h in _scan_search(self.memory, "nonny")}
        self.assertEqual(scanned, {"nora": 6, "guests": 2})

    def test_snippet_explains_matched_alias(self):
        self.write_nora()
        for env in ({}, {"MEMBOARD_NO_INDEX": "1"}):
            def snip(q):
                return [h for h in search(self.memory, q, home=self.home, env=env) if h.page == "nora"][0].snippet

            self.assertEqual(snip("nonny"), "'Nonny' is an alias of 'Nora'. Who she is")
            self.assertEqual(snip("nonny birthday"), "'Nonny' is an alias of 'Nora'. Birthday is in March.")
            self.assertEqual(snip("nonny spouse"), "'Nonny' and 'my spouse' are aliases of 'Nora'. Who she is")
            self.assertEqual(snip("nora"), "# Nora")
            self.assertEqual(snip("nora nonny"), "'Nonny' is an alias of 'Nora'. # Nora")

    def write_retired_facts(self):
        def write_p(name, body):
            (self.memory / "pages" / (name + ".md")).write_text(
                "---\nsummary: %s\nupdated: 2026-12-07\nauthors: [codex]\n---\n\n%s" % (name, body),
                encoding="utf-8",
            )

        write_p("car", "# Car\n\nIt is blue.\n\n## Before\n\n- Until 2026-11-30: It is red, red red.\n- Until 2025-05-01: red again.\n")
        write_p("paint", "# Paint\n\nRed paint comes from the hardware store.\n")
        write_p("bike", "# Bike\n\nThe bike is black.\n\n## Before\n\n- Until 2026-01-01: black and cyan.\n")
        write_p("gym", "# Gym\n\nYoga classes on Mondays (expires 2020-01-01).\n")
        write_p("mondays", "# Mondays\n\nYoga moved to Tuesdays.\n")

    def test_current_snippet_beats_before_snippet(self):
        self.write_retired_facts()
        for env in ({}, {"MEMBOARD_NO_INDEX": "1"}):
            hit = [h for h in search(self.memory, "black cyan", home=self.home, env=env) if h.page == "bike"][0]
            self.assertEqual(hit.snippet, "The bike is black.", env)
            self.assertTrue(hit.current)

    def test_before_only_match_marked_and_ranked_last(self):
        self.write_retired_facts()
        for env in ({}, {"MEMBOARD_NO_INDEX": "1"}):
            hits = search(self.memory, "red", home=self.home, env=env)
            self.assertEqual([h.page for h in hits], ["paint", "car"], env)
            self.assertEqual([h.current for h in hits], [True, False])
            self.assertEqual(hits[1].snippet, "No longer current (until 2026-11-30): It is red, red red.")
            self.assertEqual(hits[0].snippet, "Red paint comes from the hardware store.")

    def test_expired_line_marked_and_ranked_last(self):
        self.write_retired_facts()
        for env in ({}, {"MEMBOARD_NO_INDEX": "1"}):
            hits = search(self.memory, "yoga monday", home=self.home, env=env)
            self.assertEqual([h.page for h in hits], ["mondays", "gym"], env)
            self.assertFalse(hits[1].current)
            self.assertEqual(hits[1].snippet, "No longer current (expired 2020-01-01): Yoga classes on Mondays.")
            earlier = search(self.memory, "yoga classes", home=self.home, env=env, today=date(2019, 6, 1))
            self.assertEqual(earlier[0].page, "gym")
            self.assertTrue(earlier[0].current)
            self.assertEqual(earlier[0].snippet, "Yoga classes on Mondays (expires 2020-01-01).")

    def test_summary_match_hides_before_note(self):
        (self.memory / "pages" / "bicycle.md").write_text(
            "---\nsummary: The red bicycle\n---\n\n# Bicycle\n\nHas gears.\n\n## Before\n\n"
            "- Until 2026-01-01: was red with a basket.\n",
            encoding="utf-8",
        )
        for env in ({}, {"MEMBOARD_NO_INDEX": "1"}):
            hit = search(self.memory, "red", home=self.home, env=env)[0]
            self.assertEqual((hit.page, hit.snippet, hit.current), ("bicycle", "The red bicycle", True))

    def test_search_result_defaults_to_current(self):
        self.assertTrue(SearchResult(page="a", title="A", summary="", score=1, snippet="").current)

    def test_parse_lines_and_split_before(self):
        body = (
            "# T\n\nOne (expires 2020-01-01).\n```\n## Before\n```\n\n"
            "## Before\n\n- Until 2026-11-30: two\n- three\n\n## Other\n\nfour\n"
        )
        lines = search_mod.parse_lines(body)
        self.assertEqual(
            [(ln.text, ln.in_before, ln.until) for ln in lines if ln.in_before],
            [("- Until 2026-11-30: two", True, "2026-11-30"), ("- three", True, None)],
        )
        one = [ln for ln in lines if ln.text.startswith("One")][0]
        self.assertEqual((one.expires, one.content), (date(2020, 1, 1), "One."))
        self.assertFalse(one.is_current(date(2021, 1, 1)))
        self.assertTrue(one.is_current(date(2020, 1, 1)))
        outside, inside = search_mod.split_before(body)
        self.assertEqual(inside, "- Until 2026-11-30: two\n- three")
        self.assertIn("four", outside)
        self.assertIn("```\n## Before\n```", outside)

    def test_empty_or_stopword_only_queries(self):
        self.assertEqual(self.search(""), [])
        self.assertEqual(self.search("the and or of"), [])
        self.assertEqual(self.search("x"), [])
        self.assertEqual(query_words("The quotes of THE agency, the agency"), ["quotes", "agency"])

    def test_limit(self):
        self.assertEqual(len(self.search("email backup", limit=2)), 2)
        self.assertEqual(self.search("email", limit=0), [])

    def test_uses_external_index(self):
        self.search("email")
        db = index.index_db_path(self.memory, self.home, {})
        self.assertTrue(db.is_file())
        self.assertIn(self.home, db.parents)
        self.assertNotIn(self.memory, db.parents)

    def test_disable_index_via_env_var(self):
        with mock.patch.dict(os.environ, {"MEMBOARD_NO_INDEX": "1"}):
            hits = search(self.memory, "email backup", home=self.home, env={})
        self.assertEqual([h.page for h in hits], [h.page for h in _scan_search(self.memory, "email backup")])
        hits = search(self.memory, "email", home=self.home, env={"MEMBOARD_NO_INDEX": "1"})
        self.assertEqual([h.score for h in hits], [12, 1])
        self.assertFalse(index.index_db_path(self.memory, self.home, {}).exists())

    def test_corrupted_index_directory_falls_back_to_scan(self):
        index.index_db_path(self.memory, self.home, {}).mkdir(parents=True)
        hits = self.search("email backup")
        self.assertEqual([h.page for h in hits], ["team-email", "cloud-backup", "disks", "quotes"])


if __name__ == "__main__":
    unittest.main()
