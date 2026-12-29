"""CLI contract tests for pair_audit_jobs.py exit codes and JSON output."""

from __future__ import annotations

import json
import os
import unittest

from _autorefine.exploration_map import ExplorationMap
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json
from tests.support.processes import run_cli, run_cli_json


class PairAuditJobsCliTests(unittest.TestCase):
    def test_reconcile_split_verdict_exits_11(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        payload = run_cli_json(
            "autorefine.py", "audit",
            "reconcile",
            "--session-dir", sdir,
            "--behavior-id", "b1",
            "--evidence-revision", rev,
            "--judge1-verdict", "implemented",
            "--judge1-note", "Looks ok in destination_00.",
            "--judge2-verdict", "missing",
            "--judge2-note", "Missing in destination_00.",
            expect_rc=11,
        )
        self.assertEqual(payload["action"], "rejudge_once")

    def test_reconcile_capture_mismatch_exits_14(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        mm_payload = json.dumps(
            {
                "behavior_id": "b1",
                "evidence_revision": rev,
                "verdict": "capture_mismatch",
                "note": "destination_00.png shows desktop wallpaper.",
            }
        )
        payload = run_cli_json(
            "autorefine.py", "audit",
            "reconcile",
            "--session-dir", sdir,
            "--behavior-id", "b1",
            "--judge1-json", mm_payload,
            "--judge2-json", mm_payload,
            expect_rc=14,
        )
        self.assertEqual(payload["action"], "recapture_required")

    def test_prepare_with_zero_app_frames_exits_nonzero(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = sb.path("src")
        src_png = sb.png("src", "e1.png")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[src_png])

        empty_run = sb.path("run-2")
        os.makedirs(os.path.join(empty_run, "cases"), exist_ok=True)
        proc = run_cli(
            "autorefine.py", "audit",
            "prepare",
            "--session-dir", sdir,
            "--source-captures", src_caps,
            "--app-run-dir", empty_run,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_reconcile_rejects_foreign_session_jobs_dir_without_mutating_behaviors(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_a = sb.paired_session("session_a")
        session_b = sb.paired_session("session_b")
        src_a, app_a = sb.capture_dirs("e1")
        sb.behavior(session_a, "b1", edge_id="e1", frames=[os.path.join(src_a, "e1.png")])
        sb.judged_ready(session_a, "b1", src_a, app_a)

        src_b = sb.png("src_b", "e2.png", color="red")
        app_b = sb.png("app_b", "e2.png", color="white")
        sb.behavior(session_b, "b1", edge_id="e2", frames=[src_b])
        sb.observation(session_b, "b1", frames=[app_b], then_app="Session B observation.")

        proc = run_cli(
            "autorefine.py", "audit",
            "reconcile",
            "--session-dir", session_b,
            "--jobs-dir", os.path.join(session_a, "pair_jobs"),
            "--behavior-id", "b1",
            "--judge1-verdict", "implemented",
            "--judge1-note", "Verified in destination_00.png.",
            "--judge2-verdict", "implemented",
            "--judge2-note", "Verified in destination_00.png.",
        )
        self.assertEqual(proc.returncode, 2)
        beh_b = ExplorationMap.iter_behaviors(read_json(sb.map_path(session_b)))[0]
        self.assertEqual(beh_b["status"], "pending")

    def test_reconcile_rejects_foreign_session_map_flag_without_mutating_behaviors(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_a = sb.paired_session("session_a")
        session_b = sb.paired_session("session_b")
        map_b = sb.exploration_map(os.path.join(session_b, "exploration_map.json"))
        src_a, app_a = sb.capture_dirs("e0")
        sb.behavior(session_a, "b1", edge_id="e0", frames=[os.path.join(src_a, "e0.png")])
        plan = sb.judged_ready(session_a, "b1", src_a, app_a)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        proc = run_cli(
            "autorefine.py", "audit",
            "reconcile",
            "--session-dir", session_a,
            "--map", map_b,
            "--behavior-id", "b1",
            "--evidence-revision", rev,
            "--judge1-verdict", "implemented",
            "--judge1-note", "Verified in destination_00.png.",
            "--judge2-verdict", "implemented",
            "--judge2-note", "Verified in destination_00.png.",
        )
        self.assertEqual(proc.returncode, 2)
        beh_a = ExplorationMap.iter_behaviors(read_json(sb.map_path(session_a)))[0]
        self.assertEqual(beh_a["status"], "pending")
