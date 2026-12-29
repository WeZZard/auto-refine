"""Unit tests for embedded edge behavior persistence, provenance, and verdict guards in _autorefine.exploration_map."""

from __future__ import annotations

import os
import unittest

from _autorefine.exploration_map import (
    ExplorationMap,
    init_exploration_map,
    record_app_observation,
    record_behavior_verdict,
    upsert_behavior,
    upsert_edge,
    upsert_node,
)
from _autorefine.ledgers import DefectLedger

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json
from tests.support.media import make_png


class EmbeddedBehaviorTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = make_temp_dir(self)
        self.builder = SessionBuilder(tmp)
        self.session_dir = self.builder.path("session")
        self.map_path = self.builder.map_path(self.session_dir)

    def test_cli_cannot_set_implemented_directly(self) -> None:
        frame = self.builder.png("frame.png")
        self.builder.behavior(self.session_dir, "b1", frames=[frame])

        with self.assertRaises(ValueError):
            record_behavior_verdict(self.map_path, behavior_id="b1", status="implemented")

        stored = ExplorationMap.iter_behaviors(read_json(self.map_path))
        self.assertEqual(stored[0]["status"], "pending")

    def test_init_exploration_map_keeps_existing_behaviors(self) -> None:
        frame = self.builder.png("frame.png")
        init_exploration_map(self.map_path)
        self.builder.behavior(self.session_dir, "b1", frames=[frame], edge_id="e1")

        init_exploration_map(self.map_path)

        stored = ExplorationMap.iter_behaviors(read_json(self.map_path))
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["behavior_id"], "b1")
        self.assertEqual(stored[0]["edge_id"], "e1")

    def test_upsert_behavior_requires_source_frames_when_edge_has_no_source_capture(self) -> None:
        self.builder.ensure_edge(self.session_dir, "e1")

        with self.assertRaises(ValueError):
            upsert_behavior(
                self.map_path,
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
        self.builder.ensure_edge(self.session_dir, "e1")

        with self.assertRaises(ValueError):
            upsert_behavior(
                self.map_path,
                behavior_id="b_motion_leak",
                edge_id="e1",
                title="Open panel",
                given="Screen ready.",
                when="Click item.",
                then_source="Panel slides in.",
                motion_summary=".inspector 280ms",
                source_frames=[frame],
            )

    def test_upsert_behavior_allows_quoted_visible_text_and_inherits_node_context(self) -> None:
        frame = self.builder.png("frame.png")
        self.builder.ensure_edge(
            self.session_dir,
            "e1",
            environment={"appearance": "dark"},
            dataset_id="standard_devices",
        )

        entry = upsert_behavior(
            self.map_path,
            behavior_id="b_channel",
            edge_id="e1",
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

        record_app_observation(self.map_path, behavior_id="b_img", then_app="Green panel shown.", app_frames=[app_frame])
        record_behavior_verdict(
            self.map_path,
            behavior_id="b_img",
            status="implemented",
            verdict_note="Verified in destination_00.png.",
            judges=[{"judge_id": "judge_1", "verdict": "implemented", "note": "destination_00.png"}],
            _internal_verified_reconcile=True,
        )

        make_png(src_frame, color="red")
        updated = self.builder.behavior(self.session_dir, "b_img", frames=[src_frame])
        self.assertNotEqual(updated["source_evidence"]["fingerprint"], first_fp)
        self.assertEqual(updated["status"], "pending")
        self.assertIsNone(updated["app_observation"])
        self.assertEqual(updated["judges"], [])

    def test_map_and_defect_instances_stay_bound_to_initial_directory_after_chdir(self) -> None:
        dir_a = self.builder.path("session_a")
        dir_b = self.builder.path("session_b")
        os.makedirs(dir_a, exist_ok=True)
        os.makedirs(dir_b, exist_ok=True)
        make_png(os.path.join(dir_a, "frame.png"), color="green")

        orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(dir_a)

        emap = ExplorationMap("exploration_map.json")
        def_ledger = DefectLedger("defects.json")
        emap.init()
        emap.upsert_node(node_id="s0", screen="home")
        emap.upsert_edge(edge_id="e1", kind="launch", from_node="entry", to_node="s0")
        def_ledger.init()

        os.chdir(dir_b)
        emap.upsert_behavior(
            behavior_id="b_chdir",
            edge_id="e1",
            title="Stays bound",
            given="Screen ready.",
            when="Tap button.",
            then_source="Banner appears.",
            source_frames=["frame.png"],
        )
        emap.record_app_observation(
            behavior_id="b_chdir",
            then_app="Banner appears.",
            app_frames=["frame.png"],
        )
        def_ledger.record(defect_id="d_chdir", title="Button clips")

        self.assertEqual(os.listdir(dir_b), [])
        stored_behs = ExplorationMap.iter_behaviors(read_json(os.path.join(dir_a, "exploration_map.json")))
        self.assertEqual(stored_behs[0]["behavior_id"], "b_chdir")
        self.assertEqual(read_json(os.path.join(dir_a, "defects.json"))["defects"][0]["defect_id"], "d_chdir")

    def test_relative_evidence_frames_resolve_against_session_anchor_over_cwd_collision(self) -> None:
        from _autorefine.primitives import sha256_file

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

        emap = ExplorationMap(os.path.join(dir_session, "exploration_map.json"))
        emap.init()
        emap.upsert_node(node_id="s0", screen="home")
        emap.upsert_edge(edge_id="e1", kind="launch", from_node="entry", to_node="s0")
        entry = emap.upsert_behavior(
            behavior_id="b_anchor",
            edge_id="e1",
            title="Anchor precedence",
            given="Screen ready.",
            when="Tap button.",
            then_source="Banner appears.",
            source_frames=["frame.png"],
        )
        self.assertEqual(entry["source_evidence"]["frame_sha256s"], [sha256_file(session_frame)])
        obs = emap.record_app_observation(
            behavior_id="b_anchor",
            then_app="Banner appears.",
            app_frames=["frame.png"],
        )
        self.assertEqual(obs["app_observation"]["frame_sha256s"], [sha256_file(session_frame)])


if __name__ == "__main__":
    unittest.main()
