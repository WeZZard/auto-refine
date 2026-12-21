"""Unit tests for behavior ledger persistence, provenance, and verdict guards in _autorefine.ledger."""

from __future__ import annotations

import tempfile
import unittest

from _autorefine.ledger import init_behaviors_file, record_behavior_verdict, upsert_behavior

from tests.support.builders import SessionBuilder
from tests.support.files import read_json


class BehaviorLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(tmp)
        self.session_dir = self.builder.path("session")
        self.behaviors_path = self.builder.behaviors_path(self.session_dir)

    def test_cli_cannot_set_implemented_directly(self) -> None:
        frame = self.builder.png("frame.png")
        self.builder.behavior(self.session_dir, "b1", frames=[frame])

        with self.assertRaises(ValueError):
            record_behavior_verdict(self.behaviors_path, behavior_id="b1", status="implemented")

        stored = read_json(self.behaviors_path)
        self.assertEqual(stored["behaviors"][0]["status"], "pending")

    def test_init_behaviors_keeps_existing_behaviors(self) -> None:
        frame = self.builder.png("frame.png")
        init_behaviors_file(self.behaviors_path)
        self.builder.behavior(self.session_dir, "b1", frames=[frame], scenario_id="s1")

        init_behaviors_file(self.behaviors_path)

        stored = read_json(self.behaviors_path)
        self.assertEqual(len(stored["behaviors"]), 1)
        self.assertEqual(stored["behaviors"][0]["behavior_id"], "b1")

    def test_recorded_operation_requires_source_frames(self) -> None:
        init_behaviors_file(self.behaviors_path)

        with self.assertRaises(ValueError):
            upsert_behavior(
                self.behaviors_path,
                behavior_id="b_no_ev",
                scenario_id="sc1",
                origin="recorded_operation",
                title="No frames",
                given="Ready.",
                when="Click.",
                then_source="Opens.",
                source_frames=[],
            )

    def test_upsert_behavior_rejects_css_selector_in_motion_summary(self) -> None:
        frame = self.builder.png("frame.png")
        init_behaviors_file(self.behaviors_path)

        with self.assertRaises(ValueError):
            upsert_behavior(
                self.behaviors_path,
                behavior_id="b_motion_leak",
                scenario_id="sc1",
                title="Open panel",
                given="Screen ready.",
                when="Click item.",
                then_source="Panel slides in.",
                motion_summary=".inspector 280ms",
                source_frames=[frame],
            )

    def test_upsert_behavior_allows_quoted_visible_text(self) -> None:
        frame = self.builder.png("frame.png")
        init_behaviors_file(self.behaviors_path)

        entry = upsert_behavior(
            self.behaviors_path,
            behavior_id="b_channel",
            scenario_id="sc1",
            title="Select channel",
            given="Sidebar is visible.",
            when='You click the "#general" channel row.',
            then_source='The header title updates to "#general".',
            source_frames=[frame],
        )
        self.assertEqual(entry["behavior_id"], "b_channel")
        self.assertEqual(entry["then_source"], 'The header title updates to "#general".')


if __name__ == "__main__":
    unittest.main()
