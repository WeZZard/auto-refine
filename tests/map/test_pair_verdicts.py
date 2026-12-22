"""Unit tests for unmatched pair resolution and multi-behavior pair verdict aggregation in _autorefine.map."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.map import (
    aggregate_pair_verdict_onto_map,
    record_defect,
    set_path_status,
    upsert_path,
    upsert_unmatched_interaction,
    validate_map,
)

from tests.support.builders import HOME_STEP, SessionBuilder
from tests.support.files import read_json


class PairVerdictTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(tmp)

    def test_wiring_unmatched_pair_resolves_it(self) -> None:
        map_path = self.builder.exploration_map(
            self.builder.path("session", "exploration_map.json"),
            with_home_path=False,
        )
        upsert_unmatched_interaction(
            map_path,
            pair_id="p_shared",
            scenario_id="sc1",
            description="Open panel",
            source_action="Click",
        )
        upsert_path(
            map_path,
            path_id="path1",
            title="Path 1",
            steps=[
                {
                    **HOME_STEP,
                    "action": "Click",
                    "accessibility_target": "btn",
                    "expected_outcome": "Opens",
                    "interaction_pair": {"pair_id": "p_shared", "scenario_id": "sc1", "mode": "interaction"},
                }
            ],
        )

        diagnostics = validate_map(map_path)
        self.assertTrue(diagnostics["valid"], diagnostics["errors"])
        self.assertEqual(read_json(map_path).get("unmatched_interactions"), [])

    def test_pair_verdict_aggregates_all_behaviors(self) -> None:
        session_dir = self.builder.paired_session()
        map_path = self.builder.exploration_map(
            os.path.join(session_dir, "exploration_map.json"),
            with_home_path=False,
        )
        upsert_path(
            map_path,
            path_id="path1",
            title="Path 1",
            steps=[
                {
                    **HOME_STEP,
                    "action": "Click",
                    "accessibility_target": "btn",
                    "expected_outcome": "Opens",
                    "interaction_pair": {"pair_id": "p_shared", "scenario_id": "sc1", "mode": "interaction"},
                }
            ],
        )

        src_caps, app_caps = self.builder.capture_dirs("sc1")
        src_frame = os.path.join(src_caps, "sc1.png")
        app_frame = os.path.join(app_caps, "sc1.png")
        for behavior_id, aspect in (("b_motion", "motion"), ("b_copy", "copy")):
            self.builder.behavior(
                session_dir,
                behavior_id,
                frames=[src_frame],
                scenario_id="sc1",
                pair_id="p_shared",
                aspect=aspect,
                title=behavior_id,
            )

        self.builder.prepare(session_dir, src_caps, app_caps)
        for behavior_id in ("b_motion", "b_copy"):
            self.builder.observation(session_dir, behavior_id, frames=[app_frame], then_app="Observed.")
        self.builder.prepare(session_dir, src_caps, app_caps)

        self.builder.reconcile(
            session_dir,
            "b_motion",
            judge1_verdict="missing",
            judge1_note="app_00",
            judge2_verdict="missing",
            judge2_note="app_00",
            map_path=map_path,
        )
        self.builder.reconcile(
            session_dir,
            "b_copy",
            judge1_verdict="implemented",
            judge1_note="app_00",
            judge2_verdict="implemented",
            judge2_note="app_00",
            map_path=map_path,
        )

        updated = aggregate_pair_verdict_onto_map(map_path, self.builder.behaviors_path(session_dir), "p_shared")
        self.assertTrue(updated)
        pair_entry = read_json(map_path)["paths"][0]["steps"][0]["interaction_pair"]
        self.assertEqual(pair_entry["state"], "judged")
        self.assertEqual(pair_entry["verdict"], "missing")

    def test_pending_behavior_without_observation_stays_not_captured_and_guards_path_pass(self) -> None:
        session_dir = self.builder.paired_session()
        map_path = self.builder.exploration_map(
            os.path.join(session_dir, "exploration_map.json"),
            with_home_path=False,
        )
        upsert_path(
            map_path,
            path_id="path1",
            title="Path 1",
            steps=[
                {
                    **HOME_STEP,
                    "action": "Click",
                    "accessibility_target": "btn",
                    "expected_outcome": "Opens",
                    "interaction_pair": {"pair_id": "p_guard", "scenario_id": "sc1", "mode": "interaction"},
                }
            ],
        )
        src_frame = self.builder.png("src.png", color="green")
        app_frame = self.builder.png("app.png", color="blue")
        self.builder.behavior(session_dir, "b1", frames=[src_frame], scenario_id="sc1", pair_id="p_guard")

        aggregate_pair_verdict_onto_map(map_path, self.builder.behaviors_path(session_dir), "p_guard")
        pair_before = read_json(map_path)["paths"][0]["steps"][0]["interaction_pair"]
        self.assertEqual(pair_before["state"], "not_captured")

        # Cannot pass path while interaction_pair is still not_captured.
        with self.assertRaisesRegex(ValueError, "cannot have status='passed'"):
            set_path_status(map_path, "path1", "passed")

        # Creating a defect with after_note alone defaults to open; status='fixed' requires after media.
        created_def = record_defect(
            map_path,
            path_id="path1",
            defect_id="d1",
            title="Button label clips at compact width",
            before_frame=src_frame,
            after_note="Pending verification screenshot.",
        )
        self.assertEqual(created_def["status"], "open")
        with self.assertRaisesRegex(ValueError, "without verified after-frame or after-video"):
            record_defect(map_path, path_id="path1", defect_id="d1", status="fixed")

        # Once app observation is recorded, pair state advances to captured.
        self.builder.observation(session_dir, "b1", frames=[app_frame], then_app="Opens cleanly.")
        aggregate_pair_verdict_onto_map(map_path, self.builder.behaviors_path(session_dir), "p_guard")
        pair_obs = read_json(map_path)["paths"][0]["steps"][0]["interaction_pair"]
        self.assertEqual(pair_obs["state"], "captured")

        # Still cannot pass path while defect d1 is open.
        with self.assertRaisesRegex(ValueError, "defect 'd1' has status='open'"):
            set_path_status(map_path, "path1", "passed")

        record_defect(
            map_path,
            path_id="path1",
            defect_id="d1",
            status="fixed",
            after_frame=app_frame,
            what_changed=["The button label now fits without clipping."],
        )
        passed_entry = set_path_status(map_path, "path1", "passed")
        self.assertEqual(passed_entry["status"], "passed")
        self.assertTrue(validate_map(map_path)["valid"])


if __name__ == "__main__":
    unittest.main()
