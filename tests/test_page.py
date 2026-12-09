"""Unit tests for page frontmatter, aliases, index parsing, and legacy Spanish key compatibility."""
import tempfile
import unittest
from pathlib import Path

from memboard import page as pg


class AliasesAndFrontmatterTests(unittest.TestCase):
    NO_ALIASES = (
        "---\n"
        "summary: Household admin details\n"
        "updated: 2026-12-07\n"
        "authors: [codex, ana]\n"
        "locations:\n"
        "  - Home · Office\n"
        "superseded-by: other\n"
        "custom: preserved\n"
        "---\n\n"
        "# Nora\n\n"
        "Likes green tea.\n"
    )

    def test_without_aliases_roundtrips_unchanged(self):
        loaded = pg.read_text("nora", self.NO_ALIASES)
        self.assertNotIn("aliases", loaded.fields)
        self.assertEqual(pg.aliases_of(loaded), [])
        self.assertEqual(pg.compose(loaded), self.NO_ALIASES)
        self.assertEqual(pg.index_line(loaded), "- [[nora]] — Household admin details · Home · Office")

    def test_with_aliases_serializes_inline_after_locations(self):
        loaded = pg.read_text("nora", self.NO_ALIASES)
        loaded.fields["aliases"] = ["Nonny", "partner"]
        text = pg.compose(loaded)
        self.assertIn("  - Home · Office\naliases: [Nonny, partner]\nsuperseded-by: other\n", text)
        reloaded = pg.read_text("nora", text)
        self.assertEqual(reloaded.fields["aliases"], ["Nonny", "partner"])
        self.assertEqual(pg.aliases_of(reloaded), ["Nonny", "partner"])
        self.assertEqual(pg.compose(reloaded), text)
        self.assertEqual(pg.index_line(reloaded), pg.index_line(loaded))

    def test_aliases_of_deduplicates_and_normalizes(self):
        def get(val):
            return pg.aliases_of(pg.Page("x", {"aliases": val}))

        self.assertEqual(
            get(["Nonny", " nonny ", "NONNÝ", "", "  best   friend ", "'Nora'"]),
            ["Nonny", "best friend", "Nora"],
        )
        self.assertEqual(get("Nonny"), ["Nonny"])
        self.assertEqual(get("Nonny, partner"), ["Nonny", "partner"])
        self.assertEqual(get(""), [])
        self.assertEqual(get([]), [])
        self.assertEqual(pg.aliases_of(pg.Page("x")), [])
        # Block-style YAML list is also accepted on read and composed inline.
        loaded = pg.read_text("x", "---\nsummary: r\naliases:\n  - Nonny\n  - Partner\n---\n\n# X\n")
        self.assertEqual(pg.aliases_of(loaded), ["Nonny", "Partner"])
        self.assertIn("aliases: [Nonny, Partner]\n", pg.compose(loaded))

    def test_legacy_spanish_frontmatter_keys_normalize_on_read(self):
        raw = (
            "---\n"
            "resumen: Notas de la casa\n"
            "actualizado: 2026-12-01\n"
            "firmas: [codex]\n"
            "lugares:\n"
            "  - Estudio\n"
            "alias: [Casita]\n"
            "vencida-por: nueva-casa\n"
            "---\n\n"
            "# La casa\n\nTexto.\n"
        )
        loaded = pg.read_text("la-casa", raw)
        self.assertEqual(loaded.summary, "Notas de la casa")
        self.assertEqual(loaded.updated, "2026-12-01")
        self.assertEqual(loaded.authors, ["codex"])
        self.assertEqual(loaded.locations, ["Estudio"])
        self.assertEqual(pg.aliases_of(loaded), ["Casita"])
        self.assertEqual(loaded.superseded_by, "nueva-casa")

    def test_legacy_index_sections_work_for_always_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            mem = Path(tmp)
            (mem / "MEMORIA.md").write_text("# Reglas\n", encoding="utf-8")
            (mem / "indice.md").write_text(
                "# Índice\n\n## Leer siempre\n\n- [[uno]] — Primero\n\n## Lo demás\n\n- [[dos]] — Segundo\n",
                encoding="utf-8",
            )
            idx = pg.read_index(mem)
            self.assertTrue(any(pg.is_always_read(sec) and "uno" in idx.names(sec) for sec, _ in idx.sections))
            self.assertTrue(any(pg.is_other_section(sec) and "dos" in idx.names(sec) for sec, _ in idx.sections))


if __name__ == "__main__":
    unittest.main()
