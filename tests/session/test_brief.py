"""Unit tests for v2 session brief persistence, two clean schemas, and chronological user instructions."""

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

    def test_instruction_order_and_two_schemas_are_preserved(self) -> None:
        proto_html = write_text(self.builder.path("prototype.html"), "<p>Proto</p>\n")
        mock_json = write_text(self.builder.path("mock.json"), "{}\n")
        brief_path = self.builder.path("session", "brief.json")

        init_or_update_brief(
            brief_path,
            source_kind="prototype",
            source_paths=[proto_html, mock_json],
            instructions=["Prefer light appearance."],
            destination_name="Computer",
            project_path=self.tmp,
            destination_target="ComputerMac",
            destination_platform="macOS",
            destination_version="27",
        )
        init_or_update_brief(brief_path, instructions=["Prefer dark appearance."])
        init_or_update_brief(brief_path, instructions=["Prefer light appearance."])

        brief = read_json(brief_path)
        self.assertEqual(brief["source"]["kind"], "prototype")
        self.assertEqual(len(brief["source"]["paths"]), 2)
        self.assertNotIn("name", brief["source"])
        self.assertNotIn("runtime", brief["source"])
        self.assertEqual(brief["destination"]["kind"], "product")
        self.assertEqual(brief["destination"]["target"], "ComputerMac")
        self.assertNotIn("ui_technology", brief["destination"])
        self.assertEqual(
            [item["quote"] for item in brief["instructions"]],
            ["Prefer light appearance.", "Prefer dark appearance.", "Prefer light appearance."],
        )
        self.assertEqual([item["sequence"] for item in brief["instructions"]], [1, 2, 3])

    def test_self_reference_shortcut_for_product_refinement(self) -> None:
        brief_path = self.builder.path("refine", "brief.json")
        brief = init_or_update_brief(
            brief_path,
            source_kind="product",
            self_reference=True,
            destination_name="Calendar",
            project_path=self.tmp,
            destination_target="CalendarMac",
            destination_platform="macOS",
        )
        self.assertEqual(brief["source"], {"kind": "product", "self_reference": True})
        self.assertEqual(brief["destination"]["name"], "Calendar")


if __name__ == "__main__":
    unittest.main()
