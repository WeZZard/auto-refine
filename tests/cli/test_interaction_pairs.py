"""CLI contract tests for core/scripts/interaction_pairs.py."""

from __future__ import annotations

import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import read_json
from tests.support.processes import run_cli, run_cli_json


class InteractionPairsCliTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(tmp)
        self.session_dir = self.builder.path("session")

    def test_upsert_behavior_with_css_selector_in_then_source_exits_two(self) -> None:
        frame = self.builder.png("frame.png")
        run_cli_json("interaction_pairs.py", "init-behaviors", "--session-dir", self.session_dir)

        proc = run_cli(
            "interaction_pairs.py",
            "upsert-behavior",
            "--session-dir",
            self.session_dir,
            "--behavior-id",
            "b_css",
            "--scenario-id",
            "sc1",
            "--title",
            "Open panel",
            "--given",
            "Screen is ready.",
            "--when",
            "You click the item.",
            "--then-source",
            "A .inspector panel opens.",
            "--source-frames",
            frame,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("Error:", proc.stderr)

    def test_record_verdict_with_implemented_status_exits_nonzero(self) -> None:
        frame = self.builder.png("frame.png")
        self.builder.behavior(self.session_dir, "b1", frames=[frame])

        proc = run_cli(
            "interaction_pairs.py",
            "record-verdict",
            "--session-dir",
            self.session_dir,
            "--behavior-id",
            "b1",
            "--status",
            "implemented",
        )
        self.assertNotEqual(proc.returncode, 0)
        stored = read_json(self.builder.behaviors_path(self.session_dir))
        self.assertEqual(stored["behaviors"][0]["status"], "pending")

    def test_list_divergences_filters_records_by_scenario_id(self) -> None:
        map_path = self.builder.exploration_map(self.builder.path("session", "exploration_map.json"))
        run_cli_json(
            "interaction_pairs.py",
            "record-divergence",
            "--map",
            map_path,
            "--divergence-id",
            "div_toolbar",
            "--scenario-id",
            "sc1",
            "--summary",
            "Compact toolbar spacing.",
        )
        run_cli_json(
            "interaction_pairs.py",
            "record-divergence",
            "--map",
            map_path,
            "--divergence-id",
            "div_sidebar",
            "--scenario-id",
            "sc2",
            "--summary",
            "Sidebar width clamp.",
        )

        filtered = run_cli_json(
            "interaction_pairs.py",
            "list-divergences",
            "--map",
            map_path,
            "--scenario-id",
            "sc1",
        )
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["divergences"][0]["divergence_id"], "div_toolbar")


if __name__ == "__main__":
    unittest.main()
