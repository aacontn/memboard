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
        self.write_page("carolina", make_page("Carolina", "Caro, my partner"))
        self.write_page("coffee", make_page("Coffee", "espresso"))
        warnings, report = self.duplicate_warnings()
        self.assertEqual(warnings, [])
        self.assertTrue(report.ok)

    def test_alias_matches_title(self):
        self.write_page("carolina", make_page("Carolina", "Caro"))
        self.write_page("person-3", make_page("CARÓ"))
        warnings, report = self.duplicate_warnings()
        self.assertEqual(warnings, [
            "pages/carolina.md: might duplicate pages/person-3.md because 'Caro' is an alias of one "
            "and the title of the other; consider merging them if they cover the same topic"
        ])
        self.assertTrue(report.ok)

    def test_alias_matches_alias(self):
        self.write_page("carolina", make_page("Carolina", "Caro, my partner"))
        self.write_page("caro-notes", make_page("Caro Notes", "My Partner"))
        self.assertEqual(self.duplicate_warnings()[0], [
            "pages/caro-notes.md: might duplicate pages/carolina.md because both use 'My Partner' "
            "as alias; consider merging them if they cover the same topic"
        ])

    def test_slug_matches_alias_with_hyphens_as_spaces(self):
        self.write_page("my-partner", make_page("House notes"))
        self.write_page("carolina", make_page("Carolina", "My partner"))
        self.assertEqual(self.duplicate_warnings()[0], [
            "pages/carolina.md: might duplicate pages/my-partner.md because 'My partner' is an alias "
            "of one and the slug of the other; consider merging them if they cover the same topic"
        ])

    def test_title_matches_title(self):
        self.write_page("coffee", make_page("El café"))
        self.write_page("morning-coffee", make_page("El Cafe"))
        warnings = self.duplicate_warnings()[0]
        self.assertEqual(len(warnings), 1)
        self.assertIn("both use 'El café' as title", warnings[0])

    def test_same_pair_warned_only_once(self):
        self.write_page("carolina", make_page("Carolina", "Caro, Chela"))
        self.write_page("caro", make_page("Caro", "Carolina, Chela"))
        warnings = self.duplicate_warnings()[0]
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("pages/caro.md: might duplicate pages/carolina.md"))
        self.assertEqual(
            len(health.possible_duplicates({n: health.pg.read(self.memory / "pages" / (n + ".md")) for n in ("caro", "carolina")})),
            1,
        )

    def test_page_never_duplicates_itself(self):
        self.write_page("carolina", make_page("Carolina", "carolina, Carolína, Caro, caro"))
        self.assertEqual(self.duplicate_warnings()[0], [])

    def test_no_warning_when_one_supersedes_the_other(self):
        self.write_page("caro", make_page("Caro", superseded="carolina"))
        self.write_page("carolina", make_page("Carolina", "Caro"))
        self.assertEqual(self.duplicate_warnings()[0], [])
        self.write_page("caro", make_page("Caro"))
        self.write_page("carolina", make_page("Carolina", "Caro", superseded="caro"))
        self.write_page("chela", make_page("Chela", "Caro"))
        warnings = self.duplicate_warnings()[0]
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("pages/chela.md" in w for w in warnings))

    def test_possible_duplicates_tuple_fields(self):
        self.write_page("carolina", make_page("Carolina", "Caro"))
        self.write_page("caro", make_page("Other topic"))
        loaded = {n: health.pg.read(self.memory / "pages" / (n + ".md")) for n in ("caro", "carolina")}
        self.assertEqual(health.possible_duplicates(loaded), [("caro", "carolina", "Caro", "name", "alias")])


if __name__ == "__main__":
    unittest.main()
