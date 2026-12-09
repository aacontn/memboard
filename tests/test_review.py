"""Tests for memory consolidation review: prompt generation, JSON extraction, and mock runner."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from memboard import proposals, review

NOW = datetime(2026, 12, 6, 10, 30, 0)

INDEX = "# Index\n\n## Always read\n\n- [[style]] — How to respond\n\n## Other\n\n- [[travel]] — Routes\n"
PAGE = "---\nsummary: {s}\nupdated: 2026-01-31\nauthors: [agent-one]\n---\n\n# {t}\n\n{c}\n"


def shell_cmd(parts):
    """Join argv as an owner would enter it in settings."""
    if os.name == "nt":
        return subprocess.list2cmdline(parts)
    return " ".join(shlex.quote(p) for p in parts)


AGENT_SCRIPT = (
    "import sys, json; d = sys.stdin.buffer.read().decode('utf-8'); assert 'travel' in d; "
    "print('Done:'); print(json.dumps([{'kind': 'cleanup', 'title': 'Split travel page', "
    "'why': 'Travel mixes routes and hotels.', 'pages': ['travel'], "
    "'changes': [{'page': 'travel', 'append': 'Split.'}]}]))"
)
FAIL_SCRIPT = "import sys; sys.stdin.buffer.read(); sys.stderr.write('crashed'); sys.exit(3)"


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.memory = Path(self.tmp.name) / "memory"
        (self.memory / "pages").mkdir(parents=True)
        (self.memory / "MEMORY.md").write_text("# How it works\n", encoding="utf-8")
        (self.memory / "index.md").write_bytes(INDEX.encode("utf-8"))
        (self.memory / "log.md").write_bytes("# Log\n".encode("utf-8"))
        for name, summary, title, body in (
            ("style", "How to respond", "Style", "Short. See [[travel]]."),
            ("travel", "Routes", "Travel", "By train. See [[hotels]]."),
        ):
            (self.memory / "pages" / (name + ".md")).write_bytes(
                PAGE.format(s=summary, t=title, c=body).encode("utf-8")
            )

    def tearDown(self):
        self.tmp.cleanup()

    def log_text(self) -> str:
        return (self.memory / "log.md").read_bytes().decode("utf-8")

    def test_prompt_lists_existing_metadata_without_bodies_unless_full(self):
        received = proposals.receive(
            self.memory,
            [
                {
                    "title": "Merge style and travel",
                    "why": "Similar topics.",
                    "pages": ["style", "travel"],
                    "changes": [{"page": "style", "append": "See travel."}],
                },
                {
                    "title": "Review style",
                    "why": "It is short.",
                    "pages": ["style"],
                    "changes": [{"page": "style", "append": "More."}],
                },
            ],
            "review",
            now=NOW,
        )
        self.assertEqual(len(received.saved), 2)
        proposals.reject(self.memory, received.saved[0].id, "owner", now=NOW)

        text = review.prompt(self.memory, home=self.home, now=NOW)
        self.assertIn(str(self.memory), text)
        self.assertIn("MEMORY.md", text)
        self.assertIn("- style — How to respond", text)
        self.assertIn("- travel — Routes", text)
        self.assertIn("section: Always read", text)
        self.assertIn("'Merge style and travel'", text)
        self.assertIn("'Review style'", text)
        self.assertIn("at most 12", text)
        self.assertIn("travel -> [[hotels]]", text)
        for kind in proposals.KINDS:
            self.assertIn("- %s:" % kind, text)
        self.assertNotIn("recipes", text)
        self.assertNotIn("=====", text)
        self.assertNotIn("By train.", text)

        full = review.prompt(self.memory, home=self.home, full=True, now=NOW)
        self.assertIn("===== pages/style.md =====", full)
        self.assertIn("===== pages/travel.md =====", full)
        self.assertIn("By train. See [[hotels]].", full)

    def test_extract_json(self):
        self.assertEqual(review.extract_json('[{"a": 1}]'), [{"a": 1}])
        self.assertEqual(review.extract_json('Here:\n```json\n[{"a": 1}]\n```\nDone.'), [{"a": 1}])
        self.assertEqual(review.extract_json('Output: [ {"a": 1} ] nothing else.'), [{"a": 1}])
        self.assertEqual(review.extract_json("[]"), [])
        self.assertIsNone(review.extract_json("Nothing found."))
        self.assertIsNone(review.extract_json('{"a": 1}'))
        self.assertIsNone(review.extract_json("[not valid json]"))

    def test_receive_response_saves_and_logs(self):
        response = (
            'Checked.\n```json\n[{"kind": "cleanup", "title": "Split travel page", "why": "Too long.", '
            '"pages": ["travel"], "changes": [{"page": "travel", "append": "Split."}]}, {"title": "No why"}]\n```\n'
        )
        received = review.receive_response(self.memory, response, "review", now=NOW)
        self.assertEqual(len(received.saved), 1)
        self.assertEqual(len(received.discarded), 1)
        self.assertEqual(proposals.list_proposals(self.memory)[0].title, "Split travel page")
        self.assertEqual(
            review.latest(self.memory),
            {"when": "2026-12-06 10:30", "from": "review", "saved": 1, "discarded": 1},
        )
        self.assertIn(
            "## [2026-12-06 10:30] review | Memory review\nBy review. Memory review left 1 proposal.",
            self.log_text(),
        )

        empty = review.receive_response(self.memory, "Could not read memory.", "codex", now=NOW)
        self.assertEqual(empty.saved, [])
        self.assertEqual(empty.discarded, ["Response did not contain a valid JSON proposal list."])
        self.assertEqual(review.latest(self.memory)["from"], "codex")
        self.assertEqual(review.latest(self.memory)["saved"], 0)

    def test_no_reviews(self):
        self.assertIsNone(review.latest(self.memory))

    def test_run_mock_agent(self):
        received, msg = review.run(
            self.memory, shell_cmd([sys.executable, "-c", AGENT_SCRIPT]), home=self.home, now=NOW
        )
        self.assertIsNotNone(received, msg)
        self.assertEqual(msg, "Review left 1 proposal.")
        self.assertEqual([p.title for p in received.saved], ["Split travel page"])
        self.assertEqual(review.latest(self.memory)["saved"], 1)

    def test_run_failing_agent(self):
        received, msg = review.run(
            self.memory, shell_cmd([sys.executable, "-c", FAIL_SCRIPT]), home=self.home, now=NOW
        )
        self.assertIsNone(received)
        self.assertIn("code 3", msg)
        self.assertIn("crashed", msg)
        self.assertIsNone(review.latest(self.memory))

    def test_run_missing_program_or_empty_command(self):
        received, msg = review.run(
            self.memory, "nonexistent-review-command-xyz --flag", home=self.home, now=NOW
        )
        self.assertIsNone(received)
        self.assertIn("nonexistent-review-command-xyz", msg)
        received, msg = review.run(self.memory, "   ", home=self.home, now=NOW)
        self.assertIsNone(received)
        self.assertIn("review.command", msg)

    def test_run_times_out(self):
        slow = "import sys, time; sys.stdin.buffer.read(); time.sleep(10)"
        received, msg = review.run(
            self.memory, shell_cmd([sys.executable, "-c", slow]), timeout=1, home=self.home, now=NOW
        )
        self.assertIsNone(received)
        self.assertIn("1 seconds", msg)


if __name__ == "__main__":
    unittest.main()
