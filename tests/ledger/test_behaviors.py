"""Unit tests for v2 behavior ledger persistence, provenance, and verdict guards in _autorefine.ledger."""

from __future__ import annotations

import os
import unittest

from _autorefine.ledger import (
    init_behaviors_file,
    record_app_observation,
    record_behavior_verdict,
    upsert_behavior,
)
from _autorefine.ledger.ledgers import BehaviorLedger, DefectLedger

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json
from tests.support.media import make_png


class BehaviorLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = make_temp_dir(self)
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

    def test_ledger_instances_stay_bound_to_initial_directory_after_chdir(self) -> None:
        dir_a = self.builder.path("session_a")
        dir_b = self.builder.path("session_b")
        os.makedirs(dir_a, exist_ok=True)
        os.makedirs(dir_b, exist_ok=True)
        make_png(os.path.join(dir_a, "frame.png"), color="green")

        orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(dir_a)

        beh_ledger = BehaviorLedger("behaviors.json")
        def_ledger = DefectLedger("defects.json")
        beh_ledger.init()
        def_ledger.init()

        os.chdir(dir_b)
        beh_ledger.upsert(
            behavior_id="b_chdir",
            edge_id="e1",
            title="Stays bound",
            given="Screen ready.",
            when="Tap button.",
            then_source="Banner appears.",
            source_frames=["frame.png"],
        )
        beh_ledger.record_app_observation(
            behavior_id="b_chdir",
            then_app="Banner appears.",
            app_frames=["frame.png"],
        )
        def_ledger.record(defect_id="d_chdir", title="Button clips")

        self.assertEqual(os.listdir(dir_b), [])
        self.assertEqual(read_json(os.path.join(dir_a, "behaviors.json"))["behaviors"][0]["behavior_id"], "b_chdir")
        self.assertEqual(read_json(os.path.join(dir_a, "defects.json"))["defects"][0]["defect_id"], "d_chdir")

    def test_relative_evidence_frames_resolve_against_session_anchor_over_cwd_collision(self) -> None:
        from _autorefine.common import sha256_file

        dir_session = self.builder.path("session_anchor")
        dir_cwd = self.builder.path("other_cwd")
        os.makedirs(dir_session, exist_ok=True)
        os.makedirs(dir_cwd, exist_ok=True)
        session_frame = make_png(os.path.join(dir_session, "frame.png"), color="green")
        cwd_frame = make_png(os.path.join(dir_cwd, "frame.png"), color="red")
        self.assertNotEqual(sha256_file(session_frame), sha256_file(cwd_frame))

        orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(dir_cwd)

        ledger = BehaviorLedger(os.path.join(dir_session, "behaviors.json"))
        ledger.init()
        entry = ledger.upsert(
            behavior_id="b_anchor",
            edge_id="e1",
            title="Anchor precedence",
            given="Screen ready.",
            when="Tap button.",
            then_source="Banner appears.",
            source_frames=["frame.png"],
        )
        self.assertEqual(entry["source_evidence"]["frame_sha256s"], [sha256_file(session_frame)])
        obs = ledger.record_app_observation(
            behavior_id="b_anchor",
            then_app="Banner appears.",
            app_frames=["frame.png"],
        )
        self.assertEqual(obs["app_observation"]["frame_sha256s"], [sha256_file(session_frame)])


if __name__ == "__main__":
    unittest.main()
