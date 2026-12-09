"""Unit tests for duplicate detection and health warnings (`health.py`)."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from memboard import health


def make_page(title: str, aliases: str = "", superseded: str = "") -> str:
    header = "---\nsummary: something\nupdated: 2026-12-07\nauthors: [codex]\n"
    if aliases:
        header += "aliases: [%s]\n" % aliases
    if superseded:
        header += "superseded-by: %s\n" % superseded
    return header + "---\n\n# %s\n\nBody text.\n" % title


class DuplicateHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "log.md").write_text("# Log\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def write_page(self, name: str, text: str) -> None:
        (self.memory / "pages" / (name + ".md")).write_text(text, encoding="utf-8")
        names = sorted(p.stem for p in (self.memory / "pages").glob("*.md"))
        (self.memory / "index.md").write_text(
            "# Index\n\n## Other\n\n" + "".join("- [[%s]] — something\n" % n for n in names),
            encoding="utf-8",
        )

    def duplicate_warnings(self):
        report = health.check(self.memory, today=date(2026, 12, 7))
        return [w for w in report.warnings if "might duplicate" in w], report

    def test_no_duplicates_produces_no_warning(self):
        self.write_page("consuelo", make_page("Consuelo", "Coni, my partner"))
        self.write_page("coffee", make_page("Coffee", "espresso"))
        warnings, report = self.duplicate_warnings()
        self.assertEqual(warnings, [])
        self.assertTrue(report.ok)

    def test_alias_matches_title(self):
        self.write_page("consuelo", make_page("Consuelo", "Coni"))
        self.write_page("person-3", make_page("CONÍ"))
        warnings, report = self.duplicate_warnings()
        self.assertEqual(warnings, [
            "pages/consuelo.md: might duplicate pages/person-3.md because 'Coni' is an alias of one "
            "and the title of the other; consider merging them if they cover the same topic"
        ])
        self.assertTrue(report.ok)

    def test_alias_matches_alias(self):
        self.write_page("consuelo", make_page("Consuelo", "Coni, my partner"))
        self.write_page("coni-notes", make_page("Coni Notes", "My Partner"))
        self.assertEqual(self.duplicate_warnings()[0], [
            "pages/coni-notes.md: might duplicate pages/consuelo.md because both use 'My Partner' "
            "as alias; consider merging them if they cover the same topic"
        ])

    def test_slug_matches_alias_with_hyphens_as_spaces(self):
        self.write_page("my-partner", make_page("House notes"))
        self.write_page("consuelo", make_page("Consuelo", "My partner"))
        self.assertEqual(self.duplicate_warnings()[0], [
            "pages/consuelo.md: might duplicate pages/my-partner.md because 'My partner' is an alias "
            "of one and the slug of the other; consider merging them if they cover the same topic"
        ])

    def test_title_matches_title(self):
        self.write_page("coffee", make_page("El café"))
        self.write_page("morning-coffee", make_page("El Cafe"))
        warnings = self.duplicate_warnings()[0]
        self.assertEqual(len(warnings), 1)
        self.assertIn("both use 'El café' as title", warnings[0])

    def test_same_pair_warned_only_once(self):
        self.write_page("consuelo", make_page("Consuelo", "Coni, Chela"))
        self.write_page("coni", make_page("Coni", "Consuelo, Chela"))
        warnings = self.duplicate_warnings()[0]
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("pages/coni.md: might duplicate pages/consuelo.md"))
        self.assertEqual(
            len(health.possible_duplicates({n: health.pg.read(self.memory / "pages" / (n + ".md")) for n in ("coni", "consuelo")})),
            1,
        )

    def test_page_never_duplicates_itself(self):
        self.write_page("consuelo", make_page("Consuelo", "consuelo, Consuélo, Coni, coni"))
        self.assertEqual(self.duplicate_warnings()[0], [])

    def test_no_warning_when_one_supersedes_the_other(self):
        self.write_page("coni", make_page("Coni", superseded="consuelo"))
        self.write_page("consuelo", make_page("Consuelo", "Coni"))
        self.assertEqual(self.duplicate_warnings()[0], [])
        self.write_page("coni", make_page("Coni"))
        self.write_page("consuelo", make_page("Consuelo", "Coni", superseded="coni"))
        self.write_page("chela", make_page("Chela", "Coni"))
        warnings = self.duplicate_warnings()[0]
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("pages/chela.md" in w for w in warnings))

    def test_possible_duplicates_tuple_fields(self):
        self.write_page("consuelo", make_page("Consuelo", "Coni"))
        self.write_page("coni", make_page("Other topic"))
        loaded = {n: health.pg.read(self.memory / "pages" / (n + ".md")) for n in ("coni", "consuelo")}
        self.assertEqual(health.possible_duplicates(loaded), [("coni", "consuelo", "Coni", "name", "alias")])


if __name__ == "__main__":
    unittest.main()
