"""Unit tests for prototype re-syncing, observation clearing, and divergence preservation."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from _autorefine.ledger import init_behaviors_file
from _autorefine.map import init_exploration_map, record_divergence
from _autorefine.workflows import sync_from_previous_session

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, write_json


class ResyncWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)

    def test_divergences_survive_map_init_after_resync(self) -> None:
        prev_dir = self.builder.path("prev")
        curr_dir = self.builder.path("curr")
        prev_map = self.builder.exploration_map(
            os.path.join(prev_dir, "exploration_map.json"),
            with_home_path=False,
        )
        curr_map = os.path.join(curr_dir, "exploration_map.json")
        record_divergence(
            prev_map,
            divergence_id="div_toolbar",
            scenario_id="sc1",
            summary="Compact toolbar.",
        )

        prev_cap = os.path.join(prev_dir, "caps")
        curr_cap = os.path.join(curr_dir, "caps")
        self.builder.png("prev", "caps", "sc1.png", color="green")
        self.builder.png("curr", "caps", "sc1.png", color="green")

        prev_behaviors = os.path.join(prev_dir, "behaviors.json")
        curr_behaviors = os.path.join(curr_dir, "behaviors.json")
        init_behaviors_file(prev_behaviors)
        init_behaviors_file(curr_behaviors)

        sync_from_previous_session(
            prev_behaviors_path=prev_behaviors,
            curr_behaviors_path=curr_behaviors,
            prev_capture_dir=prev_cap,
            curr_capture_dir=curr_cap,
            prev_map_path=prev_map,
            curr_map_path=curr_map,
        )
        init_exploration_map(
            curr_map,
            session_id="curr",
            app_name="TestApp",
            platform="macOS",
            root_screen="home",
        )
        curr_map_data = read_json(curr_map)
        self.assertEqual(len(curr_map_data.get("divergences") or []), 1)
        self.assertEqual(curr_map_data["divergences"][0]["divergence_id"], "div_toolbar")
        self.assertFalse(os.path.exists(os.path.join(curr_dir, "carried_divergences.json")))

        # Deleting the divergence and re-running idempotent map init does not resurrect it.
        curr_map_data["divergences"] = []
        write_json(curr_map, curr_map_data)
        init_exploration_map(
            curr_map,
            session_id="curr",
            app_name="TestApp",
            platform="macOS",
            root_screen="home",
        )
        self.assertEqual(read_json(curr_map).get("divergences") or [], [])

    def test_resync_requires_capture_dirs(self) -> None:
        prev_dir = self.builder.path("prev")
        curr_dir = self.builder.path("curr")
        os.makedirs(prev_dir)
        os.makedirs(curr_dir)
        frame = self.builder.png("frame.png")
        self.builder.behavior(
            prev_dir,
            "beh_one",
            frames=[frame],
            scenario_id="sc1",
            then_source="Old behavior.",
        )
        prev_behaviors = os.path.join(prev_dir, "behaviors.json")
        curr_behaviors = os.path.join(curr_dir, "behaviors.json")
        prev_payload = read_json(prev_behaviors)
        prev_payload["behaviors"][0]["status"] = "implemented"
        prev_payload["behaviors"][0]["app_observation"] = {"then_app": "Old app obs.", "frames": [frame]}
        write_json(prev_behaviors, prev_payload)
        shutil.copy2(prev_behaviors, curr_behaviors)

        with self.assertRaises(FileNotFoundError):
            sync_from_previous_session(
                prev_behaviors_path=prev_behaviors,
                curr_behaviors_path=curr_behaviors,
                prev_capture_dir=self.builder.path("missing_prev"),
                curr_capture_dir=self.builder.path("missing_curr"),
            )

        empty_prev = self.builder.path("empty_prev")
        empty_curr = self.builder.path("empty_curr")
        os.makedirs(empty_prev)
        os.makedirs(empty_curr)
        with self.assertRaises(ValueError):
            sync_from_previous_session(
                prev_behaviors_path=prev_behaviors,
                curr_behaviors_path=curr_behaviors,
                prev_capture_dir=empty_prev,
                curr_capture_dir=empty_curr,
            )

    def test_reopened_behavior_clears_stale_observation(self) -> None:
        prev_dir = self.builder.path("prev")
        curr_dir = self.builder.path("curr")
        prev_frame = self.builder.png("prev", "caps", "sc1.png", color="green")
        self.builder.png("curr", "caps", "sc1.png", color="red")

        self.builder.behavior(
            prev_dir,
            "beh_one",
            frames=[prev_frame],
            scenario_id="sc1",
            then_source="Old behavior.",
        )
        prev_behaviors = os.path.join(prev_dir, "behaviors.json")
        curr_behaviors = os.path.join(curr_dir, "behaviors.json")
        prev_payload = read_json(prev_behaviors)
        prev_payload["behaviors"][0]["status"] = "implemented"
        prev_payload["behaviors"][0]["app_observation"] = {"then_app": "Old app obs.", "frames": [prev_frame]}
        write_json(prev_behaviors, prev_payload)

        curr_payload = read_json(prev_behaviors)
        curr_payload["behaviors"][0]["carried_from_session"] = "old_sess"
        write_json(curr_behaviors, curr_payload)

        result = sync_from_previous_session(
            prev_behaviors_path=prev_behaviors,
            curr_behaviors_path=curr_behaviors,
            prev_capture_dir=os.path.join(prev_dir, "caps"),
            curr_capture_dir=os.path.join(curr_dir, "caps"),
        )
        self.assertEqual(result["reopened_behaviors"], ["beh_one"])

        after = read_json(curr_behaviors)["behaviors"][0]
        self.assertEqual(after["status"], "pending")
        self.assertIsNone(after["app_observation"])
        self.assertNotIn("carried_from_session", after)

    def test_added_behavior_flags_divergence(self) -> None:
        prev_dir = self.builder.path("prev")
        curr_dir = self.builder.path("curr")
        self.builder.png("prev", "caps", "sc2.png", color="green")
        curr_frame = self.builder.png("curr", "caps", "sc2.png", color="green")

        prev_behaviors = os.path.join(prev_dir, "behaviors.json")
        curr_behaviors = os.path.join(curr_dir, "behaviors.json")
        init_behaviors_file(prev_behaviors)
        init_behaviors_file(curr_behaviors)
        self.builder.behavior(
            curr_dir,
            "beh_added",
            frames=[curr_frame],
            scenario_id="sc2",
            title="Added",
            then_source="New behavior.",
        )

        prev_map = self.builder.exploration_map(
            os.path.join(prev_dir, "exploration_map.json"),
            with_home_path=False,
        )
        curr_map = self.builder.exploration_map(
            os.path.join(curr_dir, "exploration_map.json"),
            with_home_path=False,
        )
        record_divergence(
            prev_map,
            divergence_id="div_sc2",
            scenario_id="sc2",
            summary="App fix on sc2.",
        )

        result = sync_from_previous_session(
            prev_behaviors_path=prev_behaviors,
            curr_behaviors_path=curr_behaviors,
            prev_capture_dir=os.path.join(prev_dir, "caps"),
            curr_capture_dir=os.path.join(curr_dir, "caps"),
            prev_map_path=prev_map,
            curr_map_path=curr_map,
        )
        self.assertEqual(result["added_behaviors"], ["beh_added"])
        flagged_ids = [item["divergence_id"] for item in result["divergences_on_changed_scenarios"]]
        self.assertIn("div_sc2", flagged_ids)


if __name__ == "__main__":
    unittest.main()
