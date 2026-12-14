"""End-to-end backward-compatibility tests proving that an unmigrated pre-OSS Spanish memory
(`MEMORIA.md`, `indice.md`, `paginas/`, `bitacora.md`, `fuentes.md`, `ajustes.json`, `historial/`,
`propuestas/`, `traspasos/`, Spanish frontmatter keys & headings) continues working in place without
any file renaming or migration.
"""
import json
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from memboard import (
    config,
    context,
    gate,
    guard,
    handoff,
    health,
    index,
    page,
    paths,
    plug,
    proposals,
    provenance,
    search,
    sources,
    view,
    when,
)
from tests.test_commands import run_cli


class TestSpanishMemoryCompat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.memory = self.root / "Memboard"
        (self.memory / "paginas").mkdir(parents=True)
        (self.memory / "historial" / "objetos").mkdir(parents=True)
        (self.memory / "propuestas").mkdir(parents=True)
        (self.memory / "traspasos").mkdir(parents=True)

        cfg_dir = str(self.root / "cfg")
        p = mock.patch.dict(os.environ, {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_CONFIG_HOME": cfg_dir,
            "APPDATA": cfg_dir,
        })
        p.start()
        self.addCleanup(p.stop)

        # Authentic pre-OSS Spanish memory layout
        (self.memory / "MEMORIA.md").write_text(
            "# Cómo funciona esta memoria\n\n<!-- memboard formato 1 -->\n",
            encoding="utf-8",
        )
        (self.memory / "indice.md").write_text(
            "# Índice\n\n"
            "## Leer siempre\n\n"
            "- [[como-trabaja]] — Cómo le gusta trabajar\n\n"
            "## Lo demás\n\n"
            "- [[tienda-norte]] — La tienda del norte · GitHub · acme/tienda-norte\n",
            encoding="utf-8",
        )
        (self.memory / "paginas" / "como-trabaja.md").write_text(
            "---\n"
            "resumen: Cómo le gusta trabajar\n"
            "actualizado: 2026-02-01\n"
            "firmas: [ana]\n"
            "---\n\n"
            "# Cómo trabaja\n\n"
            "- Responde corto y en español.\n",
            encoding="utf-8",
        )
        (self.memory / "paginas" / "tienda-norte.md").write_text(
            "---\n"
            "resumen: La tienda del norte\n"
            "actualizado: 2026-02-10\n"
            "firmas: [ana, codex]\n"
            "lugares:\n"
            "  - GitHub · acme/tienda-norte\n"
            "alias: [TN, Tienda Norte]\n"
            "---\n\n"
            "# Tienda Norte\n\n"
            "- (dicho el 2026-02-10) Despliega en servidor nuevo.\n"
            "- Certificado SSL vigente (vence 2026-05-01).\n\n"
            "## Antes\n\n"
            "- Hasta 2026-01-15: Desplegaba en servidor antiguo.\n",
            encoding="utf-8",
        )
        (self.memory / "bitacora.md").write_text(
            "# Bitácora\n\n"
            "## [2026-02-10 10:00] anotar | Tienda Norte\n"
            "Por ana: cambio de servidor.\n",
            encoding="utf-8",
        )
        note_src = self.home / "notas" / "tienda.md"
        note_src.parent.mkdir(parents=True)
        note_src.write_text("Nota de tienda.\n", encoding="utf-8")
        (self.memory / "fuentes.md").write_text(
            "# Fuentes\n\n"
            "## Lugares que se siguen\n\n"
            "- `~/notas`\n\n"
            "## Leídas\n\n"
            "- `~/notas/tienda.md` · [[tienda-norte]]\n",
            encoding="utf-8",
        )
        (self.memory / "ajustes.json").write_text(
            json.dumps({"persona": "ana", "captura.modo": "sugerir"}),
            encoding="utf-8",
        )
        (self.memory / "propuestas" / "20260211-100000-aa11.json").write_text(
            json.dumps({
                "id": "20260211-100000-aa11",
                "cuando": "2026-02-11 10:00",
                "de": "codex",
                "tipo": "vencido",
                "titulo": "Actualizar horario",
                "porque": "Cambió en febrero.",
                "paginas": ["tienda-norte"],
                "cambios": [{"pagina": "tienda-norte", "agregar": "- Abre a las 9."}],
                "huellas": {},
                "clave": "vencido-tienda-norte",
                "estado": "pendiente",
                "resuelta": None,
            }),
            encoding="utf-8",
        )
        (self.memory / "traspasos" / "tienda-norte.jsonl").write_text(
            json.dumps({
                "id": "20260212-090000-bb22",
                "cuando": "2026-02-12 09:00",
                "firma": "codex",
                "carpeta": "~/Developer/tienda-norte",
                "texto": "Sigue: revisar el checkout.",
            }) + "\n",
            encoding="utf-8",
        )
        self.agents_md = self.home / "AGENTS.md"
        self.agents_md.write_text(
            "<!-- memboard: inicio · no editar -->\n"
            "Tienes una memoria en `~/Memboard`.\n"
            "<!-- memboard: fin -->\n\n"
            "# Reglas\n",
            encoding="utf-8",
        )

    def test_reads_spanish_memory_without_migration(self):
        # 1. Path discovery & settings
        self.assertTrue(paths.is_memory(self.memory))
        self.assertEqual(paths.locate(None, self.home, {}, cwd=self.memory / "paginas"), self.memory)
        self.assertEqual(config.get(self.memory, "owner", self.home), "ana")
        self.assertEqual(config.get(self.memory, "capture.mode", self.home), "propose")

        # 2. Index & Spanish frontmatter keys
        idx = page.read_index(self.memory)
        self.assertTrue(page.is_always_read(idx.sections[0][0]))
        self.assertEqual(idx.names(idx.sections[0][0]), ["como-trabaja"])
        loaded = page.read(self.memory / "paginas" / "tienda-norte.md")
        self.assertEqual(loaded.fields["summary"], "La tienda del norte")
        self.assertEqual(loaded.fields["updated"], "2026-02-10")
        self.assertEqual(loaded.authors, ["ana", "codex"])
        self.assertEqual(loaded.locations, ["GitHub · acme/tienda-norte"])
        self.assertEqual(page.aliases_of(loaded), ["TN", "Tienda Norte"])

        # 3. Search, FTS5 index, temporal queries, expiring, health, sources
        index.refresh(self.memory, self.home)
        hits = search.search(self.memory, "TN", home=self.home)
        self.assertEqual([h.page for h in hits], ["tienda-norte"])
        current_hits = search.search(self.memory, "servidor", home=self.home, today=date(2026, 3, 1))
        self.assertEqual(current_hits[0].page, "tienda-norte")
        self.assertTrue(current_hits[0].current)

        retired = when.timeline(self.memory, "tienda-norte")
        self.assertTrue(any("servidor antiguo" in span.text for span in retired))
        exp = provenance.expiring(self.memory, today=date(2026, 4, 25), warn_days=14)
        self.assertEqual(len(exp), 1)
        self.assertEqual(exp[0].date, "2026-05-01")
        self.assertTrue(health.check(self.memory, today=date(2026, 3, 1)).ok)
        self.assertTrue(sources.check(self.memory, self.home).ok)

        # 4. Context, proposals, handoffs, plug block
        ctx = context.build(self.memory, folder=self.home / "Developer" / "tienda-norte")
        self.assertIn("tienda-norte", [name for name, _ in ctx.pages])
        props = proposals.list_proposals(self.memory, proposals.PENDING)
        self.assertEqual([p.id for p in props], ["20260211-100000-aa11"])
        self.assertEqual(props[0].author, "codex")
        works = handoff.works(self.memory)
        self.assertEqual(works[0]["work"], "tienda-norte")
        self.assertIn("checkout", works[0]["text"])
        self.assertEqual(plug.plugged_memory(self.agents_md), "~/Memboard")

        # 5. Agent gate enforces Always read protection on `## Leer siempre` and writes in place in `paginas/`
        blocked = gate.note(self.memory, "como-trabaja", "codex", append="- Regla inyectada.", home=self.home, env={})
        self.assertTrue(blocked.ok)
        self.assertIsNone(blocked.id)
        self.assertTrue(blocked.proposal)
        self.assertNotIn("inyectada", (self.memory / "paginas" / "como-trabaja.md").read_text(encoding="utf-8"))

        written = gate.note(self.memory, "tienda-norte", "codex", append="- Nuevo horario de verano.",
                            why="Dato nuevo", home=self.home, env={})
        self.assertTrue(written.ok, written.message)
        self.assertIn("horario de verano", (self.memory / "paginas" / "tienda-norte.md").read_text(encoding="utf-8"))
        self.assertFalse((self.memory / "pages").exists())
        reverted = gate.undo(self.memory, written.id, "codex", home=self.home, env={})
        self.assertTrue(reverted.ok, reverted.message)
        self.assertNotIn("horario de verano", (self.memory / "paginas" / "tienda-norte.md").read_text(encoding="utf-8"))

        # 6. Web view payload + HTML + CLI commands work seamlessly
        payload = view.data(self.memory, self.home, now=datetime(2026, 3, 1, 10, 0))
        self.assertEqual(len(payload["pages"]), 2)
        self.assertIn("Tienda Norte", view.generate(self.memory, self.home))

        code, out = run_cli("search", "TN", "--memory", str(self.memory))
        self.assertEqual(code, 0, out)
        self.assertIn("paginas/tienda-norte.md", out)
        code, out = run_cli("health", str(self.memory))
        self.assertEqual(code, 0, out)
        self.assertIn("All checks passed.", out)


if __name__ == "__main__":
    unittest.main()
