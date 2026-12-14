"""Tests for the working-directory context assembler."""
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from memboard import config, context, page

TODAY = date(2026, 12, 7)
NO_INDEX = {"MEMBOARD_NO_INDEX": "1"}

INDEX = """# Index

## Always read

- [[how-to-work]] — Tone and rules

## Other
"""

CLINIC_BODY = """Chiropractic studio. Prices: [[prices]].

Site deploys on commit to main.
December promotion is 20% off (expires 2026-12-31)
November promotion is 30% off (expires 2026-11-30)



```
## Before
This stays inside code. [[not-a-link]]
```

## Before

- Until 2026-10-01: site lived elsewhere.

## Team

Managed by Nora.
"""


def try_symlink(src: Path, dst: Path, test: unittest.TestCase) -> None:
    try:
        os.symlink(str(src), str(dst))
    except OSError as err:
        test.skipTest("symlinks unavailable on this platform: %s" % err)


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        patch = mock.patch.object(Path, "home", return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)
        self.memory = self.root / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# Rules\n", encoding="utf-8")
        (self.memory / "index.md").write_text(INDEX, encoding="utf-8")
        self.drive = self.root / "drive"
        self.web = self.folder("Acme Digital/Clients/Acme Clinic/04-web-builds/web")

        self.page("how-to-work", "How to work", "Answer in English.")
        self.page("acme-digital", "Acme Digital", "The studio.", summary="The owner's agency")
        self.page("acme-clinic", "Acme Clinic", CLINIC_BODY, summary="Clinic client", updated="2026-11-30")
        self.page("prices", "Prices", "Sessions cost $50.", summary="Price list")
        self.page("campaign", "Summer Campaign", "Created for [[acme-clinic]].", summary="Summer campaign")
        self.page("unrelated", "Unrelated", "Nothing in common.")

    def folder(self, rel: str) -> Path:
        p = self.drive / rel
        p.mkdir(parents=True, exist_ok=True)
        return p

    def page(self, name, title, body, summary="A page", updated="2026-12-01", **fields):
        header = ["---", "summary: " + summary, "updated: " + updated, "authors: [codex]"]
        for k, v in fields.items():
            k = k.replace("_", "-")
            if isinstance(v, list):
                header += [k + ":"] + ["  - " + item for item in v]
            else:
                header.append("%s: %s" % (k, v))
        text = "\n".join(header + ["---", "", "# " + title, "", body, ""])
        (self.memory / "pages" / (name + ".md")).write_text(text, encoding="utf-8")

    def build(self, folder, **opts):
        opts.setdefault("max_chars", 20000)
        opts.setdefault("today", TODAY)
        opts.setdefault("env", NO_INDEX)
        return context.build(self.memory, folder, **opts)

    def names(self, res):
        return [name for name, _ in res.pages]

    def test_deepest_folder_match_first_then_neighbors(self):
        res = self.build(self.web)
        self.assertEqual(self.names(res), ["acme-clinic", "acme-digital", "prices", "campaign"])
        reasons = dict(res.pages)
        self.assertEqual(reasons["acme-clinic"], "matches folder 'Acme Clinic'")
        self.assertEqual(reasons["prices"], "linked by [[acme-clinic]]")
        self.assertEqual(reasons["campaign"], "links to [[acme-clinic]]")
        self.assertNotIn("unrelated", self.names(res))
        self.assertNotIn("not-a-link", self.names(res))
        self.assertTrue(res.text.startswith("Memboard — what your memory knows about the current working folder"))
        self.assertIn("memboard search <words>.", res.text)
        self.assertIn("### Acme Clinic ([[acme-clinic]]) · updated 2026-11-30\nChiropractic studio.", res.text)
        self.assertLess(res.text.index("[[acme-clinic]]"), res.text.index("[[acme-digital]]"))
        self.assertEqual(res.summarized, [])

    def test_symlink_resolves_to_real_folder(self):
        dev = self.home / "Developer"
        dev.mkdir()
        link = dev / "clinic-web"
        try_symlink(self.web, link, self)
        self.page("via-home", "Via Home", "Opened from symlink.", locations=["Workstation · ~/Developer/clinic-web"])
        res = self.build(link)
        self.assertEqual(self.names(res)[:2], ["via-home", "acme-clinic"])
        self.assertIn("(%s)" % self.web, res.text)
        self.assertNotIn("developer", [page.normalize(n) for n in self.names(res)])

    def test_home_folder_name_ignored(self):
        self.page("home", "Home", "The home folder.")
        inside = self.home / "project"
        inside.mkdir()
        self.assertEqual(self.build(inside).text, "")

    def test_location_path_matching(self):
        self.page("courses", "Courses", "Class notes.", locations=["Drive1 · Academy/01_Courses"])
        self.page(
            "bakery-app", "Bakery Store", "Online store.",
            locations=["Drive1 · Bakery (store/AGENTS.md and tools/payments)"],
        )
        staging = self.folder("Drive2/staging-env")
        self.page("staging-tests", "Staging Tests", "Isolated.", locations=["Drive2 · %s" % staging])
        self.page("local-rules", "Host Rules", "Core rule.", locations=["Workstation · ~/notes/RULES.md (full rule)"])
        self.page(
            "published", "Published", "Live site.",
            locations=["Web · https://example.org/site", "Host · site", "Email · Bakery"],
        )

        self.assertEqual(self.names(self.build(self.folder("Academy/01_Courses/Calculus"))), ["courses"])
        self.assertEqual(self.names(self.build(self.folder("Academy"))), ["courses"])
        self.assertEqual(self.names(self.build(self.folder("Other/01_Courses"))), [])
        res = self.build(self.folder("Bakery/tools/payments"))
        self.assertEqual(
            res.pages,
            [("bakery-app", "location 'Drive1 · Bakery (store/AGENTS.md and tools/payments)' matches or contains this folder")],
        )
        res = self.build(self.folder("Bakery/store"))
        self.assertEqual(self.names(res), ["bakery-app"])
        self.assertIn("is inside this folder", res.pages[0][1])
        self.assertEqual(self.names(self.build(self.folder("Bakery"))), ["bakery-app"])
        self.assertEqual(self.names(self.build(staging)), ["staging-tests"])
        self.assertEqual(self.names(self.build(staging / "sub")), ["staging-tests"])
        self.assertEqual(self.names(self.build(self.drive / "Drive2")), ["staging-tests"])
        self.assertEqual(self.names(self.build(self.home / "notes")), ["local-rules"])
        self.assertEqual(self.names(self.build(self.folder("example.org/site"))), [])
        self.assertEqual(self.names(self.build(self.folder("site"))), [])

    def test_containing_location_outranks_child_location(self):
        self.page("parent-loc", "Parent Loc", "One.", locations=["Disk · base/Project"])
        self.page("child-loc", "Child Loc", "Two.", locations=["Disk · Project/docs"])
        self.assertEqual(self.names(self.build(self.folder("base/Project"))), ["parent-loc", "child-loc"])

    def test_always_read_excluded(self):
        self.assertEqual(self.build(self.folder("How To Work")).text, "")
        self.page("links-always", "Links Always", "See [[how-to-work]].")
        res = self.build(self.folder("links-always"))
        self.assertEqual(self.names(res), ["links-always"])

    def test_superseded_page_swaps_in_replacement(self):
        self.page("old-p", "Old", "Old content.", superseded_by="new-p")
        self.page("new-p", "New", "Current content.")
        self.page("orphan-old", "Orphan Old", "No target.", superseded_by="nonexistent")
        res = self.build(self.folder("Old"))
        self.assertEqual(res.pages, [("new-p", "supersedes [[old-p]], which matches folder 'Old'")])
        self.assertNotIn("Old content.", res.text)
        self.assertEqual(self.build(self.folder("Orphan Old")).text, "")
        self.page("cycle-a", "Cycle A", "x", superseded_by="cycle-b")
        self.page("cycle-b", "Cycle B", "y", superseded_by="cycle-a")
        self.assertEqual(self.build(self.folder("Cycle A")).text, "")

    def test_only_current_facts_included(self):
        res = self.build(self.web)
        txt = res.text
        self.assertNotIn("# Acme Clinic\n", txt)
        self.assertNotIn("summary:", txt)
        self.assertNotIn("Until 2026-10-01", txt)
        self.assertIn("Expired (on 2026-11-30): November promotion is 30% off", txt)
        self.assertIn("December promotion is 20% off (expires 2026-12-31)", txt)
        self.assertIn("## Before\nThis stays inside code.", txt)
        self.assertIn("## Team\n\nManaged by Nora.", txt)
        self.assertNotIn("\n\n\n", txt)
        self.assertEqual(context.current_body(page.read(self.memory / "pages" / "acme-clinic.md"), date(2026, 12, 1)).count("Expired (on"), 1)
        self.assertEqual(context.current_body(page.read(self.memory / "pages" / "acme-clinic.md"), date(2026, 11, 1)).count("(expires"), 2)

    def test_budget_truncation_and_summaries(self):
        self.page("campaign", "Summer Campaign", "For [[acme-clinic]]. " + "w" * 400, summary="Summer campaign")
        full = self.build(self.web)
        header = full.text.split("\n\n")[0]
        self.assertEqual(self.build(self.web, max_chars=len(full.text)).text, full.text)

        res = self.build(self.web, max_chars=len(full.text) - 5)
        self.assertEqual(res.summarized, ["campaign"])
        self.assertIn("- [[campaign]] — Summer campaign", res.text)
        self.assertNotIn("### Summer Campaign", res.text)
        self.assertEqual(self.names(res), self.names(full))

        self.page("acme-clinic", "Acme Clinic", "z" * 3000, summary="Clinic client")
        res = self.build(self.web, max_chars=1200)
        self.assertEqual(res.summarized, ["acme-clinic"])
        self.assertIn("### Acme Digital ([[acme-digital]])", res.text)
        self.assertIn("- [[acme-clinic]] — Clinic client", res.text)
        self.assertLessEqual(len(res.text), 1200)

        for name in ("acme-digital", "prices", "campaign"):
            self.page(name, name, "z" * 3000, summary="Summary for " + name)
        overflow = "Other relevant pages (did not fit in full; open in %s):" % os.path.join(str(self.memory), "pages", "<name>.md")
        budget = len(header) + 2 + len(overflow) + 1 + len("- [[acme-clinic]] — Clinic client") + 5
        res = self.build(self.web, max_chars=budget)
        self.assertEqual(self.names(res), ["acme-clinic"])
        self.assertEqual(res.summarized, ["acme-clinic"])
        self.assertLessEqual(len(res.text), budget)

        res = self.build(self.web, max_chars=len(header) + 10)
        self.assertEqual((res.text, res.pages, res.summarized), ("", [], []))
        for b in (1, 100, 400, 900, 2000, 5000):
            self.assertLessEqual(len(self.build(self.web, max_chars=b).text), b)

    def test_first_oversized_page_is_truncated_with_continuation(self):
        long_text = "\n".join("Line %d of client background notes." % i for i in range(120))
        self.page("acme-clinic", "Acme Clinic", long_text + "\n\n```\ncode\n```\n", summary="Clinic client")
        res = self.build(self.web, max_chars=2500)
        self.assertLessEqual(len(res.text), 2500)
        self.assertEqual(self.names(res)[0], "acme-clinic")
        self.assertIn("acme-clinic", res.summarized)
        self.assertIn("### Acme Clinic ([[acme-clinic]])", res.text)
        self.assertIn("Line 0 of client", res.text)
        self.assertIn("… (continued in %s)" % os.path.join(str(self.memory), "pages", "acme-clinic.md"), res.text)
        self.assertNotIn("Line 119", res.text)
        self.assertIn("[[acme-digital]]", res.text)

        res = self.build(self.web, max_chars=800)
        self.assertNotIn("Line 0", res.text)
        self.assertIn("- [[acme-clinic]] — Clinic client", res.text)

    def test_broad_root_and_home_locations_ignored(self):
        self.page("disks", "Disks", "Storage layout.", locations=["Host · %s" % self.drive.parent.anchor, "Host · /mnt/drive and /mnt/other", "Host · ~"])
        self.page("rules", "Rules", "Core rules.", locations=["Host · ~/.agents/AGENTS.md (core rule)"])
        self.assertNotIn("disks", self.names(self.build(self.web)))
        self.assertEqual(self.names(self.build(self.home)), [])
        self.assertEqual(self.names(self.build(Path(self.web.anchor))), [])
        agents_dir = self.home / ".agents"
        agents_dir.mkdir()
        self.assertIn("rules", self.names(self.build(agents_dir)))

    def test_zero_max_chars_disables_context(self):
        self.assertEqual(self.build(self.web, max_chars=0), context.ContextResult())
        unbounded = context.build(self.memory, self.web, today=TODAY, env=NO_INDEX)
        self.assertTrue(unbounded.text)
        self.assertEqual(config.get(self.memory, "context.max_chars", self.home, {}), 3500)
        self.page("acme-clinic", "Acme Clinic", "z" * 5000)
        self.assertLessEqual(len(context.build(self.memory, self.web, today=TODAY, env=NO_INDEX).text), 3500)
        self.assertTrue(config.set_value(self.memory, "context.max_chars", "0", self.home, {})[0])
        self.assertEqual(context.build(self.memory, self.web, today=TODAY, env=NO_INDEX), context.ContextResult())

    def test_query_adds_matches_after_folder_pages(self):
        for n in range(5):
            self.page("quote-%d" % n, "Quotes %d" % n, "Quotes stay valid ten days.")
        res = self.build(self.web, query="quotes")
        names = self.names(res)
        q_matches = [n for n in names if n.startswith("quote-")]
        self.assertEqual(len(q_matches), 3)
        self.assertEqual(names[:2] + names[-2:], ["acme-clinic", "acme-digital", "prices", "campaign"])
        self.assertEqual(names[2:5], q_matches)
        self.assertEqual(dict(res.pages)[q_matches[0]], "matched search 'quotes'")
        solo = self.build(self.folder("unrelated-dir"), query="quotes")
        self.assertEqual(len(solo.pages), 3)
        self.assertEqual(self.names(self.build(self.folder("none"), query="english")), [])

    def test_neighbor_cap_is_four(self):
        links = " ".join("[[n-%d]]" % n for n in range(6))
        self.page("center", "Center", "Links to " + links)
        for n in range(6):
            self.page("n-%d" % n, "N %d" % n, "Neighbor.")
        res = self.build(self.folder("Center"))
        self.assertEqual(self.names(res), ["center", "n-0", "n-1", "n-2", "n-3"])

    def test_redacts_secrets(self):
        self.page(
            "secret-page", "Secret Page", "Account uses API_KEY=Zx9Qw8Er7Ty6Ui5Op4As3Df\n\n" + "q " * 300,
            summary="token=Zx9Qw8Er7Ty6Ui5Op4As3Df",
        )
        res = self.build(self.folder("Secret Page"))
        self.assertIn("API_KEY=[secret redacted]", res.text)
        self.assertNotIn("Zx9Qw8Er7Ty6Ui5Op4As3Df", res.text)
        summarized = self.build(self.folder("Secret Page"), max_chars=len(res.text) - 1)
        self.assertEqual(summarized.summarized, ["secret-page"])
        self.assertNotIn("Zx9Qw8Er7Ty6Ui5Op4As3Df", summarized.text)

    def test_unreadable_page_skipped(self):
        (self.memory / "pages" / "dir.md").mkdir()
        (self.memory / "pages" / "broken.md").write_bytes(b"---\nsummary: \xff\xfe\n# Broken\n")
        orig_read = page.read

        def flaky_read(path):
            if path.stem == "acme-digital":
                raise OSError("cannot read")
            return orig_read(path)

        with mock.patch("memboard.page.read", side_effect=flaky_read):
            res = self.build(self.web)
        self.assertEqual(self.names(res), ["acme-clinic", "prices", "campaign"])
        self.assertTrue(self.build(self.folder("Broken")).text.startswith("Memboard"))
        (self.memory / "index.md").unlink()
        self.assertTrue(self.build(self.web).text)
        self.assertEqual(context.build(self.root / "missing-mem", self.web, max_chars=1000).text, "")

    def test_read_only(self):
        before = {p: p.read_bytes() for p in self.memory.rglob("*") if p.is_file()}
        self.build(self.web, query="prices")
        self.assertEqual({p: p.read_bytes() for p in self.memory.rglob("*") if p.is_file()}, before)


if __name__ == "__main__":
    unittest.main()
