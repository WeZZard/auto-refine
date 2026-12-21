"""End-to-end refine-only session workflow without a conversion brief."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from tests.support.files import read_text
from tests.support.processes import run_cli_json


class RefineOnlyWorkflowTests(unittest.TestCase):
    def test_refine_only_session_wraps_up_without_brief(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        ref_repo = os.path.join(tmp, "refine_only")
        os.makedirs(ref_repo)
        cfg_ref = os.path.join(ref_repo, ".auto-refine", "config.json")

        run_cli_json(
            "refine_controller.py",
            "init-config",
            "--config", cfg_ref,
            "--app-name", "SoloApp",
            "--platform", "macOS (AppKit)",
            "--principle", "Keep toolbars crisp.",
            "--ui-test-command", "true",
            "--full-test-command", "true",
        )
        boot_ref = run_cli_json(
            "refine_controller.py",
            "bootstrap-session",
            "--config", cfg_ref,
            "--runs-root", os.path.join(ref_repo, ".auto-refine", "runs"),
            "--task", "polish",
            "--mode", "rounds",
            "--rounds", "1",
            "--root-screen", "home",
            "--now", "2026-12-21T10:00:00Z",
        )
        self.assertIsNone(boot_ref["brief_path"])

        ref_sdir = boot_ref["session_dir"]
        ref_map = boot_ref["exploration_map_path"]
        run_cli_json(
            "exploration_map.py",
            "upsert-path",
            "--map", ref_map,
            "--path-id", "home_check",
            "--title", "Home Check",
            "--priority", "P0",
            "--steps-json", json.dumps([{
                "from_screen": "home",
                "to_screen": "home",
                "action": "Open",
                "accessibility_target": "window",
                "expected_outcome": "Ready",
            }]),
        )
        run_cli_json(
            "refine_controller.py",
            "record-round",
            "--session-dir", ref_sdir,
            "--wave", "1",
            "--round-id", "round_01",
            "--path-id", "home_check",
            "--status", "pass",
            "--duration-sec", "60",
            "--now", "2026-12-21T10:01:00Z",
        )

        chk_ref = run_cli_json(
            "refine_controller.py",
            "check",
            "--session-dir", ref_sdir,
            "--for-wave",
            expect_rc=10,
        )
        self.assertEqual(chk_ref["action"], "wrap_up")
        self.assertNotIn("completion_status", chk_ref)

        rep_ref = run_cli_json("build_report.py", "--session-dir", ref_sdir)
        html_ref = read_text(rep_ref["index_html"])
        self.assertNotIn("ar-source-context-script", html_ref)
