"""CLI contract tests for pair_audit_jobs.py exit codes and JSON output."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.processes import run_cli, run_cli_json


class PairAuditJobsCliTests(unittest.TestCase):
    def test_reconcile_split_verdict_exits_11(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("sc1")
        sb.behavior(sdir, "b1", scenario_id="sc1", frames=[os.path.join(src_caps, "sc1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        payload = run_cli_json(
            "pair_audit_jobs.py",
            "reconcile",
            "--session-dir", sdir,
            "--behavior-id", "b1",
            "--judge1-verdict", "implemented",
            "--judge1-note", "Looks ok in app_00.",
            "--judge2-verdict", "missing",
            "--judge2-note", "Missing in app_00.",
            expect_rc=11,
        )
        self.assertEqual(payload["action"], "rejudge_once")

    def test_reconcile_capture_mismatch_exits_14(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("sc1")
        sb.behavior(sdir, "b1", scenario_id="sc1", frames=[os.path.join(src_caps, "sc1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        mm_payload = json.dumps(
            {"behavior_id": "b1", "verdict": "capture_mismatch", "note": "app_00.png shows desktop wallpaper."}
        )
        payload = run_cli_json(
            "pair_audit_jobs.py",
            "reconcile",
            "--session-dir", sdir,
            "--behavior-id", "b1",
            "--judge1-json", mm_payload,
            "--judge2-json", mm_payload,
            expect_rc=14,
        )
        self.assertEqual(payload["action"], "recapture_required")

    def test_prepare_with_zero_app_frames_exits_nonzero(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = sb.path("src")
        src_png = sb.png("src", "sc1.png")
        sb.behavior(sdir, "b1", scenario_id="sc1", frames=[src_png])

        empty_run = sb.path("run-2")
        os.makedirs(os.path.join(empty_run, "cases"), exist_ok=True)
        proc = run_cli(
            "pair_audit_jobs.py",
            "prepare",
            "--session-dir", sdir,
            "--source-captures", src_caps,
            "--app-run-dir", empty_run,
        )
        self.assertNotEqual(proc.returncode, 0)
