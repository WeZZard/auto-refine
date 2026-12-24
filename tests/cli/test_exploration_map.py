"""CLI contract tests for core/scripts/exploration_map.py (v2 single-root state graph)."""

from __future__ import annotations

import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json
from tests.support.processes import run_cli, run_cli_json


class ExplorationMapCliTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = make_temp_dir(self)
        self.builder = SessionBuilder(tmp)
        self.map_path = self.builder.exploration_map(self.builder.path("session", "exploration_map.json"))

    def test_validate_and_record_capture_work_on_v2_edges(self) -> None:
        png = self.builder.png("frame.png")
        run_cli_json(
            "autorefine.py", "exploration-map",
            "record-capture",
            "--map", self.map_path,
            "--edge-id", "e0",
            "--slot", "initial_capture",
            "--capture", png,
        )
        dup = run_cli(
            "autorefine.py", "exploration-map",
            "record-capture",
            "--map", self.map_path,
            "--edge-id", "e0",
            "--slot", "initial_capture",
            "--capture", png,
        )
        self.assertEqual(dup.returncode, 2)

        diagnostics = run_cli_json("autorefine.py", "exploration-map", "validate", "--map", self.map_path)
        self.assertTrue(diagnostics["valid"])
        self.assertEqual(diagnostics["entry_node_id"], "entry")

    def test_upsert_edge_clears_explicit_empty_capture_json_and_preserves_omitted_slots(self) -> None:
        src_png = self.builder.png("source.png")
        init_png = self.builder.png("initial.png")
        final_png = self.builder.png("final.png")
        for slot, frame in (("source_capture", src_png), ("initial_capture", init_png), ("final_capture", final_png)):
            run_cli_json(
                "autorefine.py", "exploration-map",
                "record-capture",
                "--map", self.map_path,
                "--edge-id", "e0",
                "--slot", slot,
                "--capture", frame,
            )

        run_cli_json(
            "autorefine.py", "exploration-map",
            "upsert-edge",
            "--map", self.map_path,
            "--edge-id", "e0",
            "--kind", "launch",
            "--from-node", "entry",
            "--to-node", "s0",
            "--source-capture-json", "{}",
        )
        edge = read_json(self.map_path)["edges"][0]
        self.assertIn("source_capture", edge)
        self.assertIsNone(edge["source_capture"])
        self.assertEqual(edge["initial_capture"], init_png)
        self.assertEqual(edge["final_capture"], final_png)


if __name__ == "__main__":
    unittest.main()
