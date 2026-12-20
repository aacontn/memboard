"""Unit tests for proposals (`proposals.py`): receive, deduplicate, accept, and reject."""
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from memboard import guard, layout, page, proposals

NOW = datetime(2026, 12, 6, 10, 30, 0)

INDEX = """# Index

## Always read

- [[tone]] — Communication style

## Other

- [[writing]] — Writing rules
- [[travel]] — Routes
"""

PAGE = "---\nsummary: {s}\nupdated: 2026-01-31\nauthors: [agent-one]\n---\n\n# {t}\n\n{b}\n"


def merge_pages():
    return {
        "kind": "duplicate",
        "title": "Merge tone and writing",
        "why": "Both state 'short and direct'.",
        "pages": ["tone", "writing"],
        "changes": [
            {"page": "tone", "body": "# Tone\n\nShort and direct, no filler.\n"},
            {"page": "writing", "superseded_by": "tone"},
        ],
    }


def new_page():
    return {
        "kind": "missing",
        "title": "Create recipes page",
        "why": "Travel links to recipes.",
        "pages": ["recipes"],
        "changes": [{"page": "recipes", "body": "# Recipes\n\nHomemade bread.\n", "summary": "Home recipes"}],
    }


class ProposalsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# How this works\n", encoding="utf-8")
        (self.memory / "index.md").write_bytes(INDEX.encode("utf-8"))
        (self.memory / "log.md").write_bytes("# Log\n".encode("utf-8"))
        for name, summary, title, body in (
            ("tone", "Communication style", "Tone", "Short and direct."),
            ("writing", "Writing rules", "Writing", "Short and direct."),
            ("travel", "Routes", "Travel", "By train. See recipes."),
        ):
            self.page_path(name).write_bytes(PAGE.format(s=summary, t=title, b=body).encode("utf-8"))

    def tearDown(self):
        self.tmp.cleanup()

    def page_path(self, name: str) -> Path:
        return self.memory / "pages" / (name + ".md")

    def receive(self, raw_list, author="review", limit=None):
        return proposals.receive(self.memory, raw_list, author, now=NOW, limit=limit)

    def one(self, raw) -> proposals.Proposal:
        rec = self.receive([raw])
        self.assertEqual(rec.discarded, [])
        self.assertEqual(len(rec.saved), 1)
        return rec.saved[0]

    def test_proposals_lock_blocks_concurrent_writes_and_resolutions(self):
        saved = self.receive([merge_pages()]).saved
        self.assertEqual(len(saved), 1)
        lock_file = layout.proposals_lock_path(self.memory)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text("99999", encoding="ascii")
        with mock.patch.object(guard, "LOCK_WAIT", 0.0):
            other = self.receive([new_page()])
            self.assertEqual(other.saved, [])
            self.assertIn("try again", other.discarded[0])
            self.assertFalse(proposals.reject(self.memory, saved[0].id, "ana").ok)
        lock_file.unlink()
        self.assertTrue(proposals.reject(self.memory, saved[0].id, "ana").ok)

    def test_receives_valid_and_explains_discarded(self):
        raw = [
            merge_pages(),
            {"why": "something", "pages": ["tone"]},
            {"title": "Missing reason", "pages": ["tone"]},
            "not a proposal",
            {"title": "Invalid targets", "why": "something", "pages": ["ghost", "Bad Name"]},
            {"title": "Empty change", "why": "something", "pages": ["tone"], "changes": [{"page": "tone"}]},
            {"title": "Both edit modes", "why": "something", "changes": [{"page": "tone", "body": "# T\n", "append": "x"}]},
            {"title": "Append missing page", "why": "something", "changes": [{"page": "ghost", "append": "x"}]},
            {"title": "New without summary", "why": "something", "changes": [{"page": "other", "body": "# Other\n"}]},
            {"title": "New without title", "why": "something", "changes": [{"page": "other", "body": "No heading.", "summary": "s"}]},
            {
                "kind": "arbitrary",
                "title": "Expand travel",
                "why": "Too short.",
                "pages": ["travel", "ghost"],
                "changes": [{"page": "travel", "append": "Add origin station."}],
            },
            new_page(),
            {"title": "Unknown field", "why": "something", "changes": [{"page": "tone", "color": "blue"}]},
        ]
        rec = self.receive(raw)
        self.assertEqual([p.title for p in rec.saved], ["Merge tone and writing", "Expand travel", "Create recipes page"])
        self.assertEqual(len(rec.discarded), 10, rec.discarded)
        self.assertIn("Proposal 2 is missing a title.", rec.discarded)
        self.assertIn("Proposal 3 is missing `why`.", rec.discarded)
        for idx in (4, 5, 6, 7, 8, 9, 10, 13):
            self.assertTrue(any((" %d" % idx) in d for d in rec.discarded), idx)

        merge, review_tr, create = rec.saved
        self.assertEqual(merge.kind, "duplicate")
        self.assertEqual(merge.author, "review")
        self.assertEqual(merge.status, proposals.PENDING)
        self.assertRegex(merge.id, r"^20261206-103000-[0-9a-f]{4}$")
        self.assertEqual(merge.when, "2026-12-06 10:30")
        self.assertEqual(set(merge.digests), {"tone", "writing"})
        self.assertEqual(merge.digests["tone"], guard.digest(self.page_path("tone").read_bytes().decode("utf-8")))
        self.assertEqual(merge.key, proposals.key_for("duplicate", ["writing", "tone"]))
        self.assertEqual(review_tr.kind, "other")
        self.assertEqual(review_tr.pages, ["travel"])
        self.assertEqual(review_tr.changes, [{"page": "travel", "append": "Add origin station."}])
        self.assertEqual(create.pages, ["recipes"])
        self.assertEqual(create.digests, {"recipes": None})

        self.assertTrue((self.memory / "proposals" / (merge.id + ".json")).is_file())
        self.assertEqual(len(proposals.list_proposals(self.memory)), 3)
        self.assertEqual(len(proposals.list_proposals(self.memory, proposals.PENDING)), 3)
        self.assertEqual(proposals.list_proposals(self.memory, proposals.REJECTED), [])
        self.assertEqual(proposals.get_proposal(self.memory, merge.id), merge)
        self.assertIsNone(proposals.get_proposal(self.memory, "../index"))
        self.assertIsNone(proposals.get_proposal(self.memory, "20261206-103000-zzzz"))

        (self.memory / "proposals" / "20261206-103000-abcd.json").write_text("{ broken", encoding="utf-8")
        self.assertEqual(len(proposals.list_proposals(self.memory)), 3)

    def test_invalid_author_discards_all(self):
        rec = self.receive([merge_pages(), new_page()], author="Bad Author")
        self.assertEqual(rec.saved, [])
        self.assertEqual(len(rec.discarded), 2)
        self.assertFalse((self.memory / "proposals").exists())

    def test_deduplicates_pending_and_rejected(self):
        first = self.one(merge_pages())
        dup = self.receive([merge_pages()])
        self.assertEqual(dup.saved, [])
        self.assertIn("pending", dup.discarded[0])
        batch = self.receive([new_page(), new_page()])
        self.assertEqual(len(batch.saved), 1)
        self.assertIn("pending", batch.discarded[0])

        self.assertTrue(proposals.reject(self.memory, first.id, "owner", now=NOW).ok)
        again = self.receive([merge_pages()])
        self.assertEqual(again.saved, [])
        self.assertIn("rejected", again.discarded[0])

    def test_limit_caps_saved_count(self):
        raw = [
            merge_pages(),
            new_page(),
            {"title": "Check travel", "why": "Short.", "pages": ["travel"], "changes": [{"page": "travel", "append": "More."}]},
        ]
        rec = self.receive(raw, limit=2)
        self.assertEqual(len(rec.saved), 2)
        self.assertEqual(len(rec.discarded), 1)
        self.assertIn("limit", rec.discarded[0])

    def test_accept_merges_two_pages(self):
        prop = self.one(merge_pages())
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.message, "Applied: Merge tone and writing. Updated 2 pages.")
        self.assertEqual(len(res.ids), 2)
        self.assertEqual(page.read(self.page_path("tone")).body, "# Tone\n\nShort and direct, no filler.")
        self.assertEqual(page.read(self.page_path("writing")).fields["superseded-by"], "tone")
        entries = guard.history(self.memory)
        self.assertEqual([e["id"] for e in entries[:2]], list(reversed(res.ids)))
        self.assertTrue(all(e["why"] == "Proposal %s: Merge tone and writing" % prop.id for e in entries[:2]))

        stored = proposals.get_proposal(self.memory, prop.id)
        self.assertEqual(stored.status, proposals.ACCEPTED)
        self.assertEqual(stored.resolved["by"], "owner")
        self.assertEqual(stored.resolved["ids"], res.ids)
        self.assertFalse(proposals.accept(self.memory, prop.id, "owner", now=NOW).ok)

    def test_accept_creates_new_page(self):
        prop = self.one(new_page())
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.message, "Applied: Create recipes page. Updated 1 page.")
        self.assertEqual(page.read(self.page_path("recipes")).summary, "Home recipes")

    def test_advisory_without_edits_is_discarded(self):
        rec = self.receive([{"kind": "contradiction", "title": "Pick style", "why": "They clash.", "pages": ["tone", "writing"]}])
        self.assertEqual(rec.saved, [])
        self.assertIn("advisory-only", rec.discarded[0])
        self.assertIn("options", rec.discarded[0])

    def advisory_stub(self) -> proposals.Proposal:
        prop = self.one({
            "kind": "contradiction",
            "title": "Pick style",
            "why": "They clash.",
            "pages": ["tone", "writing"],
            "changes": [{"page": "tone", "append": "x"}],
        })
        prop.changes, prop.digests = [], {}
        proposals._save(self.memory, prop)
        return prop

    def choices(self) -> dict:
        return {
            "kind": "contradiction",
            "title": "Style: short or detailed",
            "why": "Two pages disagree.",
            "pages": ["tone", "writing"],
            "conflicts": [{"page": "tone", "says": "Short."}, {"page": "writing", "says": "Long and detailed."}],
            "options": [
                {"title": "Keep short", "note": "Updates writing.", "changes": [{"page": "writing", "body": "# Writing\n\nShort.\n"}]},
                {"title": "Keep detailed", "changes": [{"page": "tone", "body": "# Tone\n\nLong.\n"}]},
            ],
        }

    def test_malformed_options_rejected(self):
        for bad, phrase in (
            (dict(self.choices(), options=[self.choices()["options"][0]]), "between 2 and"),
            (dict(self.choices(), options=[{"title": "No change"}, {"title": "Other"}]), "has no `changes`"),
            (dict(self.choices(), options=[{"changes": [{"page": "tone", "append": "x"}]}] * 2), "missing a title"),
            (dict(self.choices(), changes=[{"page": "tone", "append": "x"}]), "both `changes` and `options`"),
            (dict(self.choices(), options="the first"), "invalid `options`"),
        ):
            rec = self.receive([bad])
            self.assertEqual(rec.saved, [], phrase)
            self.assertIn(phrase, rec.discarded[0])

    def test_accept_option_applies_chosen_branch_only(self):
        prop = self.one(self.choices())
        self.assertEqual(prop.changes, [])
        self.assertEqual([o["title"] for o in prop.options], ["Keep short", "Keep detailed"])
        self.assertEqual(prop.conflicts[1], {"page": "writing", "says": "Long and detailed."})
        self.assertEqual(sorted(prop.digests), ["tone", "writing"])
        tone_before = self.page_path("tone").read_bytes()

        unpicked = proposals.accept(self.memory, prop.id, "owner", now=NOW)
        self.assertFalse(unpicked.ok)
        self.assertIn("1) Keep short; 2) Keep detailed", unpicked.message)
        self.assertFalse(proposals.accept(self.memory, prop.id, "owner", now=NOW, option=3).ok)

        self.assertTrue(guard.note(self.memory, "tone", "codex", append="Something else.", now=NOW).ok)
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW, option=1)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.message, "Applied: Style: short or detailed ('Keep short'). Updated 1 page.")
        self.assertIn("Short.", self.page_path("writing").read_text(encoding="utf-8"))
        self.assertNotEqual(self.page_path("tone").read_bytes(), tone_before)
        self.assertNotIn("Long.", self.page_path("tone").read_text(encoding="utf-8"))
        stored = proposals.get_proposal(self.memory, prop.id)
        self.assertEqual(stored.status, proposals.ACCEPTED)
        self.assertEqual(stored.resolved["option"], "Keep short")

    def test_chosen_option_becomes_stale_if_its_page_changed(self):
        prop = self.one(self.choices())
        self.assertTrue(guard.note(self.memory, "writing", "codex", append="Something else.", now=NOW).ok)
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW, option=1)
        self.assertFalse(res.ok)
        self.assertEqual(proposals.get_proposal(self.memory, prop.id).status, proposals.STALE)

    def test_owner_override_bodies_when_accepting(self):
        prop = self.one(self.choices())
        res = proposals.accept(
            self.memory,
            prop.id,
            "owner",
            now=NOW,
            option=2,
            bodies={"tone": "# Tone\n\nLong, but without filler.\n", "writing": "# Untouched\n"},
        )
        self.assertTrue(res.ok, res.message)
        self.assertIn("Long, but without filler.", self.page_path("tone").read_text(encoding="utf-8"))
        self.assertNotIn("Untouched", self.page_path("writing").read_text(encoding="utf-8"))
        stored = proposals.get_proposal(self.memory, prop.id)
        self.assertEqual(stored.resolved["edited"], ["tone"])
        self.assertEqual(stored.options[1]["changes"][0]["body"], "# Tone\n\nLong.\n")

    def test_advisory_stub_gets_completed_by_full_proposal(self):
        stub = self.advisory_stub()
        rec = self.receive([self.choices()], author="claude-code")
        self.assertEqual(rec.discarded, [])
        self.assertEqual([p.id for p in rec.saved], [stub.id])
        self.assertEqual(len(proposals.list_proposals(self.memory)), 1)
        completed = proposals.get_proposal(self.memory, stub.id)
        self.assertEqual(completed.title, "Style: short or detailed")
        self.assertEqual(len(completed.options), 2)
        self.assertEqual(completed.author, "claude-code")
        self.assertIn("pending", self.receive([self.choices()]).discarded[0])

    def test_accept_without_changes_marks_accepted_with_no_edits(self):
        prop = self.advisory_stub()
        before = {p.name: p.read_bytes() for p in (self.memory / "pages").glob("*.md")}
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.ids, [])
        self.assertEqual({p.name: p.read_bytes() for p in (self.memory / "pages").glob("*.md")}, before)
        self.assertEqual(proposals.get_proposal(self.memory, prop.id).status, proposals.ACCEPTED)

    def append_to_tone(self, line):
        # As capture saves them: several proposals for one page can wait at the same time.
        rec = proposals.receive(self.memory, [{"title": "Tone: " + line, "why": "Because.",
                                               "changes": [{"page": "tone", "append": line}]}],
                                "capture", now=NOW, distinct=True)
        self.assertEqual(len(rec.saved), 1, rec.discarded)
        return rec.saved[0]

    def test_accept_several_proposals_for_the_same_page(self):
        first, second = self.append_to_tone("- By train."), self.append_to_tone("- With a backpack.")
        for prop in (first, second):
            res = proposals.accept(self.memory, prop.id, "owner", now=NOW)
            self.assertTrue(res.ok, res.message)
        text = self.page_path("tone").read_text(encoding="utf-8")
        self.assertIn("- By train.", text)
        self.assertIn("- With a backpack.", text)

    def test_edited_body_does_not_overwrite_what_was_written_meanwhile(self):
        prop = self.append_to_tone("- By train.")
        base = page.read(self.page_path("tone")).body
        self.assertTrue(guard.note(self.memory, "tone", "codex", append="- Something new.", now=NOW).ok)
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW,
                               bodies={"tone": "# Tone\n\nMine.\n"}, bases={"tone": base})
        self.assertFalse(res.ok)
        self.assertIn("- Something new.", self.page_path("tone").read_text(encoding="utf-8"))
        self.assertEqual(proposals.get_proposal(self.memory, prop.id).status, proposals.PENDING)

    def test_accept_stale_proposal_fails_without_partial_writes(self):
        prop = self.one(merge_pages())
        self.assertTrue(guard.note(self.memory, "tone", "codex", append="Something else.", now=NOW).ok)
        writing_before = self.page_path("writing").read_bytes()
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW)
        self.assertFalse(res.ok)
        self.assertIn("'tone' changed", res.message)
        self.assertEqual(self.page_path("writing").read_bytes(), writing_before)
        self.assertEqual(proposals.get_proposal(self.memory, prop.id).status, proposals.STALE)

    def test_midway_failure_rolls_back_earlier_changes(self):
        tone_before = self.page_path("tone").read_bytes()
        prop = self.one({
            "title": "Two changes",
            "why": "Because.",
            "changes": [{"page": "tone", "append": "No filler."}, {"page": "writing", "summary": "x" * 300}],
        })
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW)
        self.assertFalse(res.ok)
        self.assertIn("summary", res.message.lower())
        self.assertEqual(self.page_path("tone").read_bytes(), tone_before)
        self.assertEqual(proposals.get_proposal(self.memory, prop.id).status, proposals.PENDING)

    def test_replace_and_retire_fact_inside_proposal(self):
        prop = self.one({
            "title": "No longer travels by train",
            "why": "Said 'taking the bus now'.",
            "changes": [{"page": "travel", "replace": "by train", "with_line": "By bus.", "until": "2026-12-01"}],
        })
        self.assertEqual(prop.changes, [{"page": "travel", "replace": "by train", "with_line": "By bus.", "until": "2026-12-01"}])
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW)
        self.assertTrue(res.ok, res.message)
        text = self.page_path("travel").read_text(encoding="utf-8")
        current, before = text.split("## Before")
        self.assertIn("By bus.", current)
        self.assertNotIn("train", current)
        self.assertIn("- Until 2026-12-01: By train. See recipes.", before)

        retire = self.one({
            "title": "No longer needs direct tone",
            "why": "Changed preference.",
            "changes": [{"page": "writing", "replace": "direct"}],
        })
        self.assertTrue(proposals.accept(self.memory, retire.id, "owner", now=NOW).ok)
        self.assertIn("- Until 2026-12-06: Short and direct.", self.page_path("writing").read_text(encoding="utf-8"))

    def test_invalid_replace_changes_rejected(self):
        bad_cases = [
            ({"page": "travel", "replace": "train", "append": "- Bus."}, "`replace` with `body` or `append`"),
            ({"page": "travel", "replace": "train", "body": "# Travel\n\nBus.\n"}, "`replace` with `body` or `append`"),
            ({"page": "travel", "with_line": "By bus."}, "without specifying `replace`"),
            ({"page": "travel", "append": "- Bus.", "until": "2026-12-01"}, "without specifying `replace`"),
            ({"page": "travel", "replace": 3}, "expected text"),
            ({"page": "travel", "replace": "  "}, "empty `replace`"),
            ({"page": "travel", "replace": "train", "with_line": " "}, "empty `with`"),
            ({"page": "travel", "replace": "train", "until": "yesterday"}, "YYYY-MM-DD"),
            ({"page": "travel", "replace": "airplane"}, "cannot be applied"),
            ({"page": "missing", "replace": "train"}, "does not exist"),
        ]
        for change, reason in bad_cases:
            rec = self.receive([{"title": "Change", "why": "Because.", "changes": [change]}])
            self.assertEqual(rec.saved, [], change)
            self.assertIn(reason, rec.discarded[0], change)

    def test_owner_can_override_replace_proposal_body(self):
        prop = self.one({
            "title": "Bus",
            "why": "Said 'bus'.",
            "changes": [{"page": "travel", "replace": "train", "with_line": "By bus."}],
        })
        res = proposals.accept(self.memory, prop.id, "owner", now=NOW, bodies={"travel": "# Travel\n\nBy bicycle.\n"})
        self.assertTrue(res.ok, res.message)
        text = self.page_path("travel").read_text(encoding="utf-8")
        self.assertIn("By bicycle.", text)
        self.assertNotIn("## Before", text)

    def test_reject_logs_and_blocks_reapplication(self):
        prop = self.one(merge_pages())
        res = proposals.reject(self.memory, prop.id, "owner", note="Different topics.", now=NOW)
        self.assertTrue(res.ok, res.message)
        stored = proposals.get_proposal(self.memory, prop.id)
        self.assertEqual(stored.status, proposals.REJECTED)
        self.assertEqual(stored.resolved["note"], "Different topics.")
        log_text = (self.memory / "log.md").read_bytes().decode("utf-8")
        self.assertIn(
            "## [2026-12-06 10:30] reject | Merge tone and writing\nBy owner. Rejected proposal %s." % prop.id,
            log_text,
        )
        self.assertFalse(proposals.reject(self.memory, prop.id, "owner", now=NOW).ok)
        self.assertFalse(proposals.accept(self.memory, prop.id, "owner", now=NOW).ok)

    def test_redacts_secrets_in_proposals(self):
        secret = "Q7" + "xYz4" * 6
        raw = {
            "title": "Save account",
            "why": "Says API_KEY=%s" % secret,
            "changes": [{"page": "travel", "append": "token: %s" % secret}],
        }
        prop = self.one(raw)
        self.assertNotIn(secret, prop.why)
        self.assertTrue(proposals.accept(self.memory, prop.id, "owner", now=NOW).ok)
        for p in self.memory.rglob("*"):
            if p.is_file():
                self.assertNotIn(secret, p.read_bytes().decode("utf-8", errors="replace"), p.name)


if __name__ == "__main__":
    unittest.main()
