"""Unit tests for session brief persistence and chronological user instructions."""

from __future__ import annotations

import tempfile
import unittest

from _autorefine.session import init_or_update_brief

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, write_text


class SessionBriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)

    def test_instruction_order_is_preserved(self) -> None:
        source_html = write_text(self.builder.path("wireframe.html"), "<p>Wireframe</p>\n")
        brief_path = self.builder.path("session", "brief.json")

        init_or_update_brief(
            brief_path,
            source_kind="html_wireframe",
            source_path=source_html,
            self_reference=False,
            instructions=["Prefer light appearance."],
            target_platform="macOS",
            target_version="27",
        )
        init_or_update_brief(brief_path, instructions=["Prefer dark appearance."])
        init_or_update_brief(brief_path, instructions=["Prefer light appearance."])

        brief = read_json(brief_path)
        quotes = [item["quote"] for item in brief["instructions"]]
        sequences = [item["sequence"] for item in brief["instructions"]]
        self.assertEqual(
            quotes,
            [
                "Prefer light appearance.",
                "Prefer dark appearance.",
                "Prefer light appearance.",
            ],
        )
        self.assertEqual(sequences, [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
