"""Unit tests for `exploration_map.json` v3 permanent virtual `entry` state graph and embedded behaviors."""

from __future__ import annotations

import os
import unittest

from _autorefine.ledgers import record_defect
from _autorefine.exploration_map import (
    delete_edge,
    delete_node,
    init_exploration_map,
    record_edge_capture,
    set_edge_status,
    summarize_map,
    upsert_edge,
    upsert_node,
    validate_map,
)
from _autorefine.exploration_map import ExplorationMap
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json


class ExplorationStateGraphTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_temp_dir(self)
        self.sb = SessionBuilder(self.tmp)
        self.sdir = self.sb.paired_session("session")
        self.map_path = os.path.join(self.sdir, "exploration_map.json")

    def test_virtual_entry_state_nodes_and_four_edge_kinds_validate(self) -> None:
        init_exploration_map(self.map_path)
        upsert_node(
            self.map_path,
            node_id="s0",
            screen="devices_canvas",
            title="Devices",
            environment={"appearance": "light", "window_size": "1280x800", "network": "online"},
            dataset_id="standard_devices",
        )
        upsert_node(
            self.map_path,
            node_id="s1",
            screen="detail_panel",
            title="Device Details",
            environment={"appearance": "light", "window_size": "1280x800", "network": "online"},
            dataset_id="standard_devices",
        )
        upsert_node(
            self.map_path,
            node_id="s2",
            screen="detail_panel",
            environment={"appearance": "dark", "window_size": "760x800", "network": "online"},
            dataset_id="standard_devices",
        )
        upsert_node(
            self.map_path,
            node_id="s3",
            screen="devices_canvas",
            environment={"appearance": "light", "window_size": "1280x800", "network": "online"},
            dataset_id="empty_workspace",
        )

        upsert_edge(self.map_path, edge_id="e0", kind="launch", from_node="entry", to_node="s0", status="passed")
        upsert_edge(
            self.map_path,
            edge_id="e1",
            kind="ui_action",
            from_node="s0",
            to_node="s1",
            action="Select MacBook-Air",
            surface={"kind": "responder_chain", "target": "selectDevice:"},
            status="passed",
        )
        upsert_edge(
            self.map_path,
            edge_id="e2",
            kind="environment_change",
            from_node="s1",
            to_node="s2",
            delta={"appearance": "dark", "window_size": "760x800"},
            status="passed",
        )
        upsert_edge(
            self.map_path,
            edge_id="e3",
            kind="dataset_change",
            from_node="s0",
            to_node="s3",
            dataset_id="empty_workspace",
            status="passed",
        )

        record_edge_capture(self.map_path, edge_id="e1", slot="initial_capture", capture="run-1/frame_012.png")
        with self.assertRaisesRegex(ValueError, "already has initial_capture"):
            record_edge_capture(self.map_path, edge_id="e1", slot="initial_capture", capture="run-2/frame_001.png")
        record_edge_capture(self.map_path, edge_id="e1", slot="final_capture", capture="run-3/frame_042.png")

        diag = validate_map(self.map_path)
        self.assertTrue(diag["valid"], diag)
        self.assertEqual(diag["node_count"], 4)
        self.assertEqual(diag["screen_count"], 2)
        self.assertEqual(diag["edge_count"], 4)

        summary = summarize_map(self.map_path)
        self.assertEqual(summary["edges_by_kind"]["environment_change"], 1)
        self.assertEqual(summary["edges_by_kind"]["dataset_change"], 1)

    def test_summary_distinguishes_empty_and_missing_ledgers_and_flags_conflicting_defects(self) -> None:
        self.sb.exploration_map(self.map_path)
        defects_path = self.sb.defects_path(self.sdir)
        empty = summarize_map(self.map_path)
        self.assertTrue(empty["valid"])
        self.assertEqual(empty["defect_count"], 0)
        self.assertEqual(empty["defects_by_status"]["open"], 0)
        self.assertEqual(empty["defects_by_category"]["motion"], 0)

        os.remove(defects_path)
        absent = summarize_map(self.map_path)
        self.assertTrue(absent["valid"])
        for key in ("defect_count", "defects_by_status", "defects_by_category"):
            self.assertNotIn(key, absent)

        record_defect(defects_path, defect_id="d1", title="Launch flickers", category="motion", edge_ids=["e0"])
        conflict = summarize_map(self.map_path)
        self.assertFalse(conflict["valid"])
        self.assertTrue(any("e0" in error for error in conflict["validation_errors"]))
        self.assertEqual(conflict["defect_count"], 1)
        self.assertEqual(conflict["defects_by_status"]["open"], 1)
        self.assertEqual(conflict["defects_by_category"]["motion"], 1)

    def test_open_defect_blocks_edge_passed_status(self) -> None:
        init_exploration_map(self.map_path)
        upsert_node(self.map_path, node_id="s0", screen="home")
        upsert_edge(self.map_path, edge_id="e0", kind="launch", from_node="entry", to_node="s0", status="pending")
        record_defect(
            os.path.join(self.sdir, "defects.json"),
            defect_id="d1",
            title="Overlap on launch",
            edge_ids=["e0"],
            status="open",
        )
        with self.assertRaisesRegex(ValueError, "open defects reference it"):
            set_edge_status(self.map_path, "e0", "passed")

    def test_unreachable_node_and_deleting_entry_are_rejected(self) -> None:
        init_exploration_map(self.map_path)
        upsert_node(self.map_path, node_id="s0", screen="home")
        upsert_node(self.map_path, node_id="s_orphan", screen="settings")
        upsert_edge(self.map_path, edge_id="e0", kind="launch", from_node="entry", to_node="s0")

        diag = validate_map(self.map_path)
        self.assertFalse(diag["valid"])
        self.assertEqual(diag["unreachable_nodes"], ["s_orphan"])

        with self.assertRaises(ValueError):
            delete_node(self.map_path, "entry")
        delete_node(self.map_path, "s_orphan")
        self.assertTrue(validate_map(self.map_path)["valid"])

        res = delete_edge(self.map_path, "e0", prune_orphan_nodes=True)
        self.assertEqual(res["remaining_nodes"], 0)

    def test_reconciling_embedded_behavior_updates_edge_status_atomically(self) -> None:
        init_exploration_map(self.map_path)
        upsert_node(self.map_path, node_id="s0", screen="home")
        upsert_edge(self.map_path, edge_id="e1", kind="launch", from_node="entry", to_node="s0")
        src_caps, app_caps = self.sb.capture_dirs("e1")
        self.sb.behavior(self.sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        self.sb.judged_ready(self.sdir, "b1", src_caps, app_caps)
        self.sb.reconcile(
            self.sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="implemented",
            judge2_note="Verified in destination_00.png.",
            map_path=self.map_path,
        )
        self.assertEqual(read_json(self.map_path)["edges"][0]["status"], "pending")
        self.sb.pass_quality(self.sdir)
        edge = read_json(self.map_path)["edges"][0]
        self.assertEqual(edge["status"], "passed")
        self.assertEqual([b["behavior_id"] for b in edge["behaviors"]], ["b1"])

    def test_upsert_edge_preserves_omitted_captures_and_clears_explicit_empty_captures(self) -> None:
        init_exploration_map(self.map_path)
        upsert_node(self.map_path, node_id="s0", screen="home")
        upsert_edge(
            self.map_path,
            edge_id="e0",
            kind="launch",
            from_node="entry",
            to_node="s0",
            source_capture="run-1/source.png",
            initial_capture="run-1/initial.png",
            final_capture="run-1/final.png",
        )

        # Omitting capture parameters keeps existing capture values intact.
        upsert_edge(
            self.map_path,
            edge_id="e0",
            kind="launch",
            from_node="entry",
            to_node="s0",
            action="Launch app",
        )
        preserved = read_json(self.map_path)["edges"][0]
        self.assertEqual(preserved["source_capture"], "run-1/source.png")
        self.assertEqual(preserved["initial_capture"], "run-1/initial.png")
        self.assertEqual(preserved["final_capture"], "run-1/final.png")

        # Explicitly supplying None or {} clears the corresponding capture slot to null.
        upsert_edge(
            self.map_path,
            edge_id="e0",
            kind="launch",
            from_node="entry",
            to_node="s0",
            source_capture=None,
            initial_capture={},
        )
        cleared = read_json(self.map_path)["edges"][0]
        self.assertIn("source_capture", cleared)
        self.assertIsNone(cleared["source_capture"])
        self.assertIn("initial_capture", cleared)
        self.assertIsNone(cleared["initial_capture"])
        self.assertEqual(cleared["final_capture"], "run-1/final.png")

    def test_exploration_map_instance_stays_bound_to_initial_directory_after_chdir(self) -> None:
        dir_a = self.sb.path("map_a")
        dir_b = self.sb.path("map_b")
        os.makedirs(dir_a, exist_ok=True)
        os.makedirs(dir_b, exist_ok=True)
        record_defect(
            os.path.join(dir_a, "defects.json"),
            defect_id="d_open",
            title="Open defect on e0",
            edge_ids=["e0"],
            status="open",
        )

        orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(dir_a)

        emap = ExplorationMap("exploration_map.json")
        emap.init()

        os.chdir(dir_b)
        emap.upsert_node(node_id="s0", screen="home")
        emap.upsert_edge(edge_id="e0", kind="launch", from_node="entry", to_node="s0")
        with self.assertRaises(ValueError):
            emap.set_edge_status("e0", "passed")

        summary = emap.summarize()
        self.assertEqual(summary["defect_count"], 1)
        self.assertEqual(os.listdir(dir_b), [])
        self.assertEqual(len(read_json(os.path.join(dir_a, "exploration_map.json"))["edges"]), 1)
