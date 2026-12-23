"""Unit tests for session finalization workflow, baseline banking, and invalid exploration map rejection."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.map import upsert_edge, upsert_node
from _autorefine.session import record_round_state
from _autorefine.workflows import InvalidMapError, finalize_session

from tests.support.builders import SessionBuilder, controller_args
from tests.support.files import read_json, write_json


class FinalizeWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)

    def test_finalize_builds_report_banks_baseline_and_returns_completion_summary(self) -> None:
        config_path = self.builder.project()
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "1",
        )
        map_path = boot["exploration_map_path"]
        upsert_node(map_path, node_id="s0", screen="home")
        upsert_edge(map_path, edge_id="e0", kind="launch", from_node="entry", to_node="s0", status="passed")

        record_round_state(
            boot["state_path"],
            controller_args(
                "record-round",
                "--session-dir", boot["session_dir"],
                "--wave", "1",
                "--round-id", "round_one",
                "--edge-id", "e0",
                "--status", "pass",
                "--duration-sec", "30",
            ),
        )

        summary = finalize_session(
            boot["state_path"],
            now=None,
            serve=False,
            host="127.0.0.1",
            port=0,
        )
        self.assertEqual(summary["completion_status"], "complete")
        self.assertIsNotNone(summary["report"])
        self.assertTrue(os.path.isfile(summary["report"]["index_html"]))
        self.assertIsNone(summary["server"])
        self.assertIn("baseline", summary)
        self.assertTrue(os.path.isfile(summary["baseline"]["baseline_path"]))
        manifest = read_json(os.path.join(boot["session_dir"], "manifest.json"))
        self.assertEqual(manifest["artifacts"]["report"], "report/manifest.json")

    def test_finalize_raises_invalid_map_error_when_map_is_invalid(self) -> None:
        config_path = self.builder.project()
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "1",
        )
        map_path = boot["exploration_map_path"]
        write_json(map_path, {"schema_version": 2, "entry_node_id": "", "nodes": [], "edges": []})

        with self.assertRaises(InvalidMapError):
            finalize_session(
                boot["state_path"],
                now=None,
                serve=False,
                host="127.0.0.1",
                port=0,
            )


if __name__ == "__main__":
    unittest.main()
