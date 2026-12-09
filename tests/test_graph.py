"""Unit tests for the memory wiki-link graph (`graph.py`)."""
import tempfile
import unittest
from pathlib import Path

from memboard import graph


def write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


PAGE = "---\nsummary: {s}\nupdated: 2026-01-31\nauthors: [agent-one]\n---\n\n# {t}\n\n{b}\n"


def sample_memory(root: Path) -> Path:
    memory = root / "memory"
    pages = memory / "pages"
    write_file(pages / "a.md", PAGE.format(s="Page a", t="Title a", b="See [[b]], [[c]], [[a]], and [[ghost]]."))
    write_file(pages / "b.md", PAGE.format(s="Page b", t="Title b", b="Back to [[a]] and onward to [[c]]."))
    write_file(
        pages / "c.md",
        PAGE.format(s="Page c", t="Title c", b="Nothing.\n\n```\n[[a]] is a code example\n```\n\nAnd `[[b]]` too."),
    )
    write_file(pages / "d.md", PAGE.format(s="Page d", t="Title d", b="See [[e]]."))
    write_file(pages / "e.md", PAGE.format(s="Page e", t="Title e", b="No links."))
    write_file(pages / "f.md", PAGE.format(s="Header mentions [[a]] and does not count", t="Title f", b="Isolated."))
    write_file(
        memory / "index.md",
        "# Index\n\n## Always read\n\n- [[a]] — Page a\n\n## Topics\n\n- [[b]] — Page b\n"
        "- [[c]] — Page c\n- [[f]] — Page f\n",
    )
    return memory


class GraphTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.memory = sample_memory(Path(self.tmp.name))
        self.g = graph.build(self.memory)

    def tearDown(self):
        self.tmp.cleanup()

    def test_outgoing_and_incoming_links(self):
        n = self.g.nodes
        self.assertEqual(sorted(n), ["a", "b", "c", "d", "e", "f"])
        self.assertEqual(n["a"].outgoing, ["b", "c"])
        self.assertEqual(n["a"].incoming, ["b"])
        self.assertEqual(n["b"].outgoing, ["a", "c"])
        self.assertEqual(n["c"].outgoing, [])
        self.assertEqual(n["c"].incoming, ["a", "b"])
        self.assertEqual(n["e"].incoming, ["d"])
        self.assertEqual(n["f"].outgoing, [])
        self.assertEqual(n["f"].incoming, [])

    def test_node_metadata(self):
        a = self.g.nodes["a"]
        self.assertEqual((a.title, a.summary, a.updated), ("Title a", "Page a", "2026-01-31"))
        self.assertEqual(a.authors, ["agent-one"])
        self.assertEqual(a.locations, [])
        self.assertGreater(a.bytes, 0)

    def test_section_and_always_read(self):
        n = self.g.nodes
        self.assertEqual((n["a"].section, n["a"].always_read), ("Always read", True))
        self.assertEqual((n["b"].section, n["b"].always_read), ("Topics", False))
        self.assertEqual((n["d"].section, n["d"].always_read), ("", False))

    def test_broken_orphans_and_unreferenced(self):
        self.assertEqual(self.g.broken, [("a", "ghost")])
        self.assertEqual(self.g.orphans(), ["f"])
        self.assertEqual(self.g.unreferenced(), ["d", "f"])

    def test_islands_and_most_linked(self):
        self.assertEqual(self.g.islands(), [["a", "b", "c"], ["d", "e"], ["f"]])
        self.assertEqual(self.g.most_linked(), [("c", 2), ("a", 1), ("b", 1), ("e", 1)])
        self.assertEqual(self.g.most_linked(2), [("c", 2), ("a", 1)])

    def test_empty_memory(self):
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        g = graph.build(empty)
        self.assertEqual((g.nodes, g.broken, g.islands(), g.orphans()), ({}, [], [], []))


if __name__ == "__main__":
    unittest.main()
