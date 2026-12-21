"""Unit tests for session finalization workflow and invalid exploration map rejection."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.map import upsert_path
from _autorefine.session import record_round_state
from _autorefine.workflows import InvalidMapError, finalize_session

from tests.support.builders import HOME_STEP, SessionBuilder, controller_args
from tests.support.files import write_json


class FinalizeWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)

    def test_finalize_builds_report_and_returns_completion_summary(self) -> None:
        config_path = self.builder.project()
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "1",
            "--root-screen", "home",
        )
        map_path = boot["exploration_map_path"]
        self.assertIsNotNone(map_path)
        assert map_path is not None
        upsert_path(map_path, path_id="home_check", title="Home", steps=[dict(HOME_STEP)])

        record_round_state(
            boot["state_path"],
            controller_args(
                "record-round",
                "--session-dir", boot["session_dir"],
                "--wave", "1",
                "--round-id", "round_one",
                "--path-id", "home_check",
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

    def test_finalize_raises_invalid_map_error_when_map_is_invalid(self) -> None:
        config_path = self.builder.project()
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "1",
            "--root-screen", "home",
        )
        map_path = boot["exploration_map_path"]
        self.assertIsNotNone(map_path)
        assert map_path is not None
        write_json(map_path, {"version": 2, "root_screen": "", "screens": [], "paths": []})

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
