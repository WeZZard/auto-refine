"""End-to-end product-refinement session workflow (`self_reference: true`)."""

from __future__ import annotations

import json
import os
import unittest

from tests.support.builders import quality_vote
from tests.support.media import make_png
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
            "--task", "polish", "--instruction", "Refine the launch experience.",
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
            "--status", "pending",
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "set-review", "--session-dir", ref_sdir,
            "--edge-id", "e0", "--goal", "refine", "--given", "The window is closed.", "--when", "Launch the app.",
            "--expectation", "Show a crisp toolbar and fade in the launch content.",
        )
        captures = os.path.join(tmp, "destination")
        for frame in ("before", "t_0160ms", "settled"):
            make_png(os.path.join(captures, "e0", frame + ".png"))
        prepare = ("autorefine.py", "audit", "prepare", "--session-dir", ref_sdir, "--app-captures", captures)
        job = run_cli_json(*prepare)["jobs"][0]
        self.assertEqual(job["source_frames"], [])
        self.assertIsNone(job["judge_1_prompt"])
        self.assertNotIn("crisp toolbar", read_text(job["observe_app_prompt"]))
        run_cli_json(
            "autorefine.py", "exploration-map", "record-app-observation",
            "--session-dir", ref_sdir, "--edge-id", "e0", "--then-app", "The toolbar fades in.",
            "--app-frames", ",".join(job["app_frames"]),
        )
        job = run_cli_json(*prepare)["jobs"][0]
        self.assertEqual(job["behavior_ids"], [])
        self.assertIn("crisp toolbar", read_text(job["judge_1_prompt"]))
        self.assertNotIn("source_", read_text(job["judge_2_prompt"]))
        self.assertEqual([c["check_type"] for c in job["checks"]],
                         ["interaction_check", "visual_check", "continuity_check"])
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

        pending = run_cli_json("autorefine.py", "session", "check", "--session-dir", ref_sdir)
        self.assertEqual(pending["quality_checks_remaining"], 3)
        self.assertNotIn("behaviors_total", pending)
        votes = [quality_vote(check) for check in job["checks"]]
        for vote in votes:
            reconcile = (
                "autorefine.py", "audit", "reconcile", "--session-dir", ref_sdir, "--item-id", vote["item_id"],
                "--judge1-json", json.dumps({"checks": votes}),
            )
            if vote["check_type"] == "visual_check":
                fail = quality_vote(job["checks"][1], "FAIL")
                split = (*reconcile, "--judge2-json", json.dumps(fail))
                run_cli_json(*split, expect_rc=11)
                result = run_cli_json(*split, "--tiebreaker-json", json.dumps(vote))
            else:
                result = run_cli_json(*reconcile, "--judge2-json", json.dumps(vote))
            self.assertEqual(result["final_status"], "PASS")
            self.assertNotIn("behavior_id", result)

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
        self.assertIn("Build Quality", html_ref)
        self.assertNotIn("Refine the launch experience.", html_ref)
        self.assertNotIn("Show a crisp toolbar", html_ref)
        markdown = read_text(rep_ref["summary_md"])
        self.assertIn("Quality checks passed:** 3 / 3", markdown)
        self.assertNotIn("Observed Behaviors Implemented", markdown)
        self.assertNotIn("behaviors_total", chk_ref)
