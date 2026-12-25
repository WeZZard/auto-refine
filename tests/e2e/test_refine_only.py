"""End-to-end Job 2 product-refinement session workflow (`self_reference: true`)."""

from __future__ import annotations

import os
import unittest

from tests.support.files import make_temp_dir, read_json, read_text
from tests.support.processes import run_cli_json


class RefineOnlyWorkflowTests(unittest.TestCase):
    def test_refine_only_session_uses_self_reference_and_wraps_up(self) -> None:
        tmp = make_temp_dir(self)
        ref_repo = os.path.join(tmp, "refine_only")
        os.makedirs(ref_repo)
        cfg_ref = os.path.join(ref_repo, ".auto-refine", "config.json")

        run_cli_json(
            "autorefine.py", "session",
            "init-config",
            "--config", cfg_ref,
            "--app-name", "SoloApp",
            "--platform", "macOS",
            "--principle", "Keep toolbars crisp.",
            "--ui-test-command", "true",
            "--full-test-command", "true",
        )
        boot_ref = run_cli_json(
            "autorefine.py",
            "session",
            "bootstrap",
            "--config", cfg_ref,
            "--runs-root", os.path.join(ref_repo, ".auto-refine", "runs"),
            "--project-path", ref_repo,
            "--task", "polish",
            "--mode", "rounds",
            "--rounds", "1",
            "--now", "2026-12-21T10:00:00Z",
        )
        brief = read_json(boot_ref["brief_path"])
        self.assertEqual(brief["source"], {"kind": "product", "self_reference": True})

        ref_sdir = boot_ref["session_dir"]
        ref_map = boot_ref["exploration_map_path"]
        run_cli_json("autorefine.py", "exploration-map", "upsert-node", "--map", ref_map, "--node-id", "s0", "--screen", "home", "--title", "Home")
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-edge",
            "--map", ref_map, "--edge-id", "e0", "--kind", "launch", "--from-node", "entry", "--to-node", "s0",
            "--status", "passed",
        )
        run_cli_json(
            "autorefine.py", "session",
            "record-round",
            "--session-dir", ref_sdir,
            "--wave", "1",
            "--round-id", "round_01",
            "--edge-id", "e0",
            "--status", "pass",
            "--duration-sec", "60",
            "--now", "2026-12-21T10:01:00Z",
        )

        chk_ref = run_cli_json(
            "autorefine.py", "session",
            "check",
            "--session-dir", ref_sdir,
            "--for-wave",
            expect_rc=10,
        )
        self.assertEqual(chk_ref["action"], "wrap_up")
        self.assertEqual(chk_ref.get("completion_status"), "complete")

        rep_ref = run_cli_json("autorefine.py", "report", "build", "--session-dir", ref_sdir)
        html_ref = read_text(rep_ref["index_html"])
        self.assertNotIn("ar-source-context-script", html_ref)
