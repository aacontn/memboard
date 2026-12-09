"""Unit tests for line-level fact superseding (`facts.py`) and page frontmatter aliases (`page.py`)."""
import unittest

from memboard import facts
from memboard import page as pg

BODY = """# Coffee

Drinks it without sugar.

- Supplier: North Roasters (expires 2027-03-31)
- Grind: fine

## Before

- Until 2025-06-01: used to drink it with milk.
"""


class ReplaceFactTests(unittest.TestCase):
    def test_replaces_line_and_prepends_old_fact_under_before(self):
        updated = facts.replace_fact(BODY, "supplier", "Supplier: South Coffee", "2026-12-07")
        self.assertEqual(updated, """# Coffee

Drinks it without sugar.

- Supplier: South Coffee
- Grind: fine

## Before

- Until 2026-12-07: Supplier: North Roasters
- Until 2025-06-01: used to drink it with milk.
""")

    def test_newest_before_entry_stays_on_top(self):
        one = facts.replace_fact(BODY, "grind", "Grind: medium", "2026-01-01")
        two = facts.replace_fact(one, "grind", "Grind: coarse", "2026-02-01")
        before_lines = two.split("## Before\n\n", 1)[1].splitlines()
        self.assertEqual(before_lines, [
            "- Until 2026-02-01: Grind: medium",
            "- Until 2026-01-01: Grind: fine",
            "- Until 2025-06-01: used to drink it with milk.",
        ])

    def test_case_accent_and_whitespace_insensitive_match(self):
        updated = facts.replace_fact(BODY, "  NORTH   roasters ", "Supplier: other", "2026-12-07")
        self.assertIn("- Supplier: other\n", updated)
        updated = facts.replace_fact("# T\n\nLives in   Ñuñoa.\n", "lives in nunoa", "Lives in Providencia.", "2026-12-07")
        self.assertTrue(updated.startswith("# T\n\nLives in Providencia.\n"))

    def test_no_match_raises(self):
        with self.assertRaises(facts.NoMatch) as ctx:
            facts.replace_fact(BODY, "green tea", "x", "2026-12-07")
        self.assertIn("No line", str(ctx.exception))
        self.assertIsInstance(ctx.exception, ValueError)

    def test_multiple_matches_report_count_and_samples(self):
        with self.assertRaises(facts.NoMatch) as ctx:
            facts.replace_fact(BODY, "i", "x", "2026-12-07")
        msg = str(ctx.exception)
        self.assertIn("matches 3 lines", msg)
        self.assertIn("'Drinks it without sugar.'", msg)
        self.assertIn("'- Grind: fine'", msg)

    def test_truncates_long_and_excess_samples(self):
        body = "# T\n\n" + "\n".join(
            "- Fact %d with a fairly long description that exceeds the preview character budget shown to the agent" % n
            for n in range(6)
        ) + "\n"
        with self.assertRaises(facts.NoMatch) as ctx:
            facts.replace_fact(body, "fact", "x", "2026-12-07")
        msg = str(ctx.exception)
        self.assertIn("matches 6 lines", msg)
        self.assertIn("and 3 more", msg)
        self.assertNotIn("Fact 3", msg)
        self.assertIn("…", msg)

    def test_empty_snippet_raises(self):
        with self.assertRaises(facts.NoMatch):
            facts.replace_fact(BODY, "   ", "x", "2026-12-07")

    def test_preserves_indentation_and_bullet(self):
        body = "# T\n\n- One\n  * Two old\n1. Three old\n"
        updated = facts.replace_fact(body, "two old", "Two new", "2026-12-07")
        self.assertIn("\n  * Two new\n", updated)
        self.assertIn("- Until 2026-12-07: Two old", updated)
        updated = facts.replace_fact(body, "three old", "Three new", "2026-12-07")
        self.assertIn("\n1. Three new\n", updated)
        self.assertIn("- Until 2026-12-07: Three old", updated)

    def test_explicit_prefix_on_new_line_is_respected(self):
        body = "# T\n\n- One old\n"
        self.assertIn("\n* One new\n", facts.replace_fact(body, "one old", "* One new", "2026-12-07"))
        self.assertIn("\n  One new\n", facts.replace_fact(body, "one old", "  One new", "2026-12-07"))
        plain = "# T\n\nAn old paragraph.\n"
        self.assertIn("\nA new paragraph.\n", facts.replace_fact(plain, "old paragraph", "A new paragraph.", "2026-12-07"))

    def test_removing_fact_without_replacement_leaves_clean_spacing(self):
        updated = facts.replace_fact(BODY, "without sugar", None, "2026-12-07")
        self.assertEqual(updated, """# Coffee

- Supplier: North Roasters (expires 2027-03-31)
- Grind: fine

## Before

- Until 2026-12-07: Drinks it without sugar.
- Until 2025-06-01: used to drink it with milk.
""")
        updated = facts.replace_fact(BODY, "grind", None, "2026-12-07")
        self.assertIn("- Supplier: North Roasters (expires 2027-03-31)\n\n## Before\n", updated)
        self.assertNotIn("\n\n\n", updated)

    def test_removing_last_line_when_before_absent(self):
        updated = facts.replace_fact("# T\n\nOne.\n\nTwo.\n", "two", None, "2026-12-07")
        self.assertEqual(updated, "# T\n\nOne.\n\n## Before\n\n- Until 2026-12-07: Two.\n")

    def test_creates_before_section_at_end_when_absent(self):
        updated = facts.replace_fact("# T\n\nValid ten days.\n\n\n", "ten", "Valid fifteen days.", "2026-12-07")
        self.assertEqual(updated, "# T\n\nValid fifteen days.\n\n## Before\n\n- Until 2026-12-07: Valid ten days.\n")

    def test_empty_or_prose_only_before_section(self):
        updated = facts.replace_fact("# T\n\nOne.\n\n## Before\n", "one", "Two.", "2026-12-07")
        self.assertEqual(updated, "# T\n\nTwo.\n\n## Before\n\n- Until 2026-12-07: One.\n")
        updated = facts.replace_fact("# T\n\nOne.\n\n## Before\n\nWhat used to hold.\n", "one", "Two.", "2026-12-07")
        self.assertEqual(updated, "# T\n\nTwo.\n\n## Before\n\nWhat used to hold.\n\n- Until 2026-12-07: One.\n")

    def test_before_section_in_middle_of_page(self):
        body = "# T\n\nOne.\n\n## Before\n\n- Until 2025-01-01: zero.\n\n## Notes\n\nTwo.\n"
        updated = facts.replace_fact(body, "two", "Three.", "2026-12-07")
        self.assertEqual(
            updated,
            "# T\n\nOne.\n\n## Before\n\n- Until 2026-12-07: Two.\n- Until 2025-01-01: zero.\n\n## Notes\n\nThree.\n",
        )
        empty = "# T\n\nOne.\n\n## Before\n\n## Notes\n\nTwo.\n"
        updated = facts.replace_fact(empty, "two", None, "2026-12-07")
        self.assertEqual(updated, "# T\n\nOne.\n\n## Before\n\n- Until 2026-12-07: Two.\n\n## Notes\n")

    def test_strips_expiry_tag_from_retired_fact(self):
        updated = facts.replace_fact(BODY, "supplier", None, "2026-12-07")
        self.assertIn("- Until 2026-12-07: Supplier: North Roasters\n", updated)
        updated = facts.replace_fact("# T\n\nValid ten days (vence el 31-03-2027).\n", "ten", None, "2026-12-07")
        self.assertIn("- Until 2026-12-07: Valid ten days.\n", updated)

    def test_ignores_code_blocks_before_section_and_headings(self):
        body = (
            "# House coffee\n\nCoffee with cinnamon.\n\n```\nCoffee with cinnamon in an example\n```\n\n"
            "## Old coffee\n\nNothing.\n\n## Before\n\n- Until 2025-01-01: coffee with cinnamon and clove.\n"
        )
        updated = facts.replace_fact(body, "coffee with cinnamon", "Black coffee.", "2026-12-07")
        self.assertIn("\nBlack coffee.\n", updated)
        self.assertIn("\nCoffee with cinnamon in an example\n", updated)
        self.assertIn("- Until 2026-12-07: Coffee with cinnamon.\n- Until 2025-01-01: coffee with cinnamon and clove.", updated)
        with self.assertRaises(facts.NoMatch):
            facts.replace_fact(body, "house coffee", "x", "2026-12-07")
        with self.assertRaises(facts.NoMatch):
            facts.replace_fact(body, "an example", "x", "2026-12-07")
        with self.assertRaises(facts.NoMatch):
            facts.replace_fact(body, "and clove", "x", "2026-12-07")

    def test_preserves_surrounding_text_and_trailing_newline(self):
        body = "# T\n\nOne.\nTwo.\n\n\n- three\n\n## Before\n\n- Until 2025-01-01: zero.\n"
        updated = facts.replace_fact(body, "two", "Four.", "2026-12-07")
        self.assertEqual(
            updated,
            "# T\n\nOne.\nFour.\n\n\n- three\n\n## Before\n\n- Until 2026-12-07: Two.\n- Until 2025-01-01: zero.\n",
        )
        no_newline = facts.replace_fact("# T\n\nOne.\n\n## Before\n\n- Until 2025-01-01: zero.", "one", "Two.", "2026-12-07")
        self.assertFalse(no_newline.endswith("\n"))

    def test_invalid_date_raises_value_error(self):
        for bad in ("07-12-2026", "2026-13-01", "2026-2-1", "yesterday", ""):
            with self.assertRaises(ValueError) as ctx:
                facts.replace_fact(BODY, "grind", None, bad)
            self.assertNotIsInstance(ctx.exception, facts.NoMatch)
            self.assertIn("YYYY-MM-DD", str(ctx.exception))

    def test_multiline_or_blank_replacement_raises(self):
        with self.assertRaises(ValueError):
            facts.replace_fact(BODY, "grind", "Grind:\nmedium", "2026-12-07")
        with self.assertRaises(ValueError):
            facts.replace_fact(BODY, "grind", "   ", "2026-12-07")
        self.assertIn("- Grind: medium\n", facts.replace_fact(BODY, "grind", "Grind: medium\n", "2026-12-07"))


class PageAliasesTests(unittest.TestCase):
    """Frontmatter `aliases` field parsing and composition in `page.py`."""

    WITHOUT_ALIASES = (
        "---\nsummary: Partner at home\nupdated: 2026-12-07\nauthors: [codex, ana]\nlocations:\n"
        "  - Home · Living Room\nsuperseded-by: other\ncustom: preserved\n---\n\n# Consuelo\n\nLikes tea.\n"
    )

    def test_without_aliases_roundtrips_unchanged(self):
        parsed = pg.read_text("consuelo", self.WITHOUT_ALIASES)
        self.assertNotIn("aliases", parsed.fields)
        self.assertEqual(pg.aliases_of(parsed), [])
        self.assertEqual(pg.compose(parsed), self.WITHOUT_ALIASES)
        self.assertEqual(pg.index_line(parsed), "- [[consuelo]] — Partner at home · Home · Living Room")

    def test_aliases_composed_inline_after_locations(self):
        parsed = pg.read_text("consuelo", self.WITHOUT_ALIASES)
        parsed.fields["aliases"] = ["Coni", "my partner"]
        composed = pg.compose(parsed)
        self.assertIn("  - Home · Living Room\naliases: [Coni, my partner]\nsuperseded-by: other\n", composed)
        again = pg.read_text("consuelo", composed)
        self.assertEqual(again.fields["aliases"], ["Coni", "my partner"])
        self.assertEqual(pg.aliases_of(again), ["Coni", "my partner"])
        self.assertEqual(pg.compose(again), composed)
        self.assertEqual(pg.index_line(again), pg.index_line(parsed))

    def test_aliases_of_cleans_and_deduplicates(self):
        def aliases(val):
            return pg.aliases_of(pg.Page("x", {"aliases": val}))

        self.assertEqual(aliases(["Coni", " coni ", "CONÍ", "", "  my   partner ", "'Chela'"]), ["Coni", "my partner", "Chela"])
        self.assertEqual(aliases("Coni"), ["Coni"])
        self.assertEqual(aliases("Coni, my partner"), ["Coni", "my partner"])
        self.assertEqual(aliases(""), [])
        self.assertEqual(aliases([]), [])
        self.assertEqual(pg.aliases_of(pg.Page("x")), [])
        parsed = pg.read_text("x", "---\nsummary: r\naliases:\n  - Coni\n  - Chela\n---\n\n# X\n")
        self.assertEqual(pg.aliases_of(parsed), ["Coni", "Chela"])
        self.assertIn("aliases: [Coni, Chela]\n", pg.compose(parsed))


if __name__ == "__main__":
    unittest.main()
