"""Unit tests for v2 behavior ledger persistence, provenance, and verdict guards in _autorefine.ledger."""

from __future__ import annotations

import tempfile
import unittest

from _autorefine.ledger import (
    init_behaviors_file,
    record_app_observation,
    record_behavior_verdict,
    upsert_behavior,
)

from tests.support.builders import SessionBuilder
from tests.support.files import read_json
from tests.support.media import make_png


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
        self.builder.behavior(self.session_dir, "b1", frames=[frame], edge_id="e1")

        init_behaviors_file(self.behaviors_path)

        stored = read_json(self.behaviors_path)
        self.assertEqual(len(stored["behaviors"]), 1)
        self.assertEqual(stored["behaviors"][0]["behavior_id"], "b1")
        self.assertEqual(stored["behaviors"][0]["edge_id"], "e1")

    def test_upsert_behavior_requires_source_frames(self) -> None:
        init_behaviors_file(self.behaviors_path)

        with self.assertRaises(ValueError):
            upsert_behavior(
                self.behaviors_path,
                behavior_id="b_no_ev",
                edge_id="e1",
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
                edge_id="e1",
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
            edge_id="e1",
            environment={"appearance": "dark"},
            dataset_id="standard_devices",
            title="Select channel",
            given="Sidebar is visible.",
            when='You click the "#general" channel row.',
            then_source='The header title updates to "#general".',
            source_frames=[frame],
        )
        self.assertEqual(entry["behavior_id"], "b_channel")
        self.assertEqual(entry["dataset_id"], "standard_devices")
        self.assertEqual(entry["environment"], {"appearance": "dark"})

    def test_replacing_source_frame_bytes_invalidates_implemented_verdict(self) -> None:
        src_frame = self.builder.png("source_panel.png", color="green")
        app_frame = self.builder.png("app_panel.png", color="green")
        first = self.builder.behavior(self.session_dir, "b_img", frames=[src_frame])
        first_fp = first["source_evidence"]["fingerprint"]

        record_app_observation(self.behaviors_path, behavior_id="b_img", then_app="Green panel shown.", app_frames=[app_frame])
        record_behavior_verdict(
            self.behaviors_path,
            behavior_id="b_img",
            status="implemented",
            verdict_note="Verified in app_00.png.",
            judges=[{"judge_id": "judge_1", "verdict": "implemented", "note": "app_00.png"}],
            _internal_verified_reconcile=True,
        )

        make_png(src_frame, color="red")
        updated = self.builder.behavior(self.session_dir, "b_img", frames=[src_frame])
        self.assertNotEqual(updated["source_evidence"]["fingerprint"], first_fp)
        self.assertEqual(updated["status"], "pending")
        self.assertIsNone(updated["app_observation"])
        self.assertEqual(updated["judges"], [])


if __name__ == "__main__":
    unittest.main()
