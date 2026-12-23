"""CLI contract tests for core/scripts/exploration_map.py (v2 single-root state graph)."""

from __future__ import annotations

import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.processes import run_cli, run_cli_json


class ExplorationMapCliTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(tmp)
        self.map_path = self.builder.exploration_map(self.builder.path("session", "exploration_map.json"))

    def test_validate_and_record_capture_work_on_v2_edges(self) -> None:
        png = self.builder.png("frame.png")
        run_cli_json(
            "exploration_map.py",
            "record-capture",
            "--map", self.map_path,
            "--edge-id", "e0",
            "--slot", "initial_capture",
            "--capture", png,
        )
        dup = run_cli(
            "exploration_map.py",
            "record-capture",
            "--map", self.map_path,
            "--edge-id", "e0",
            "--slot", "initial_capture",
            "--capture", png,
        )
        self.assertEqual(dup.returncode, 2)

        diagnostics = run_cli_json("exploration_map.py", "validate", "--map", self.map_path)
        self.assertTrue(diagnostics["valid"])
        self.assertEqual(diagnostics["entry_node_id"], "entry")


if __name__ == "__main__":
    unittest.main()
