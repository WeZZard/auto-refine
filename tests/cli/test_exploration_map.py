"""CLI contract tests for core/scripts/exploration_map.py."""

from __future__ import annotations

import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, write_text
from tests.support.processes import run_cli, run_cli_json


class ExplorationMapCliTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(tmp)
        self.map_path = self.builder.exploration_map(self.builder.path("session", "exploration_map.json"))

    def test_record_baseline_with_non_image_source_frame_exits_nonzero(self) -> None:
        overview_png = self.builder.png("overview.png")
        non_image = write_text(self.builder.path("notes.txt"), "not an image")

        proc = run_cli(
            "exploration_map.py",
            "record-baseline",
            "--map",
            self.map_path,
            "--path-id",
            "p1",
            "--overview-frame",
            overview_png,
            "--source-frame",
            non_image,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("Error:", proc.stderr)
        self.assertIsNone(read_json(self.map_path)["paths"][0]["baseline"])

    def test_validate_exits_zero_and_prints_json_for_connected_map(self) -> None:
        diagnostics = run_cli_json("exploration_map.py", "validate", "--map", self.map_path)
        self.assertTrue(diagnostics["valid"])
        self.assertEqual(diagnostics["connected_components"], 1)


if __name__ == "__main__":
    unittest.main()
