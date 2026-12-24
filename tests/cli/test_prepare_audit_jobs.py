"""CLI contract tests for prepare_audit_jobs.py with failed manifest cases."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from tests.support.files import make_temp_dir, read_json, write_json, write_jsonl
from tests.support.media import make_mp4, make_png
from tests.support.processes import run_cli


class PrepareAuditJobsCliTests(unittest.TestCase):
    def test_failed_only_run_schedules_zero_jobs(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "s", "run-1")
        cdir = os.path.join(run_dir, "cases", "sc1")
        make_png(os.path.join(cdir, "settle_check.png"), color="red")
        make_mp4(os.path.join(cdir, "video.mp4"), "color=c=red:s=160x120:r=30:d=0.4")
        write_json(
            os.path.join(cdir, "recording_meta.json"),
            {"case_id": "sc1", "target_fps": 30, "record_start_media_time": 10.0},
        )
        write_jsonl(os.path.join(cdir, "probe.jsonl"), [{"type": "probe_init", "media_time": 10.0}])
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s",
                "run_index": 1,
                "cases": [
                    {
                        "case_id": "sc1",
                        "status": "failed",
                        "failure_reason": "hardware_input_unavailable",
                        "video": "cases/sc1/video.mp4",
                        "recording_meta": "cases/sc1/recording_meta.json",
                        "probe_log": "cases/sc1/probe.jsonl",
                    }
                ],
            },
        )

        with mock.patch.dict(os.environ, {"AUTO_REFINE_QUEUE_ROOT": os.path.join(tmp, "queues")}):
            proc = run_cli("autorefine.py", "capture", "slice", "--run-dir", run_dir)
        self.assertNotIn("Traceback", proc.stderr)
        if proc.returncode == 0:
            plan_native = read_json(os.path.join(run_dir, "audit_plan.json"))
            self.assertEqual(len(plan_native["jobs"]), 0)
        else:
            self.assertNotEqual(proc.returncode, 0)

    def test_mixed_manifest_with_non_numeric_failed_exit_code_schedules_valid_case(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "s", "run-1")
        good_dir = os.path.join(run_dir, "cases", "good_case")
        make_mp4(os.path.join(good_dir, "video.mp4"), "color=c=green:s=160x120:r=30:d=0.3")
        write_json(
            os.path.join(good_dir, "recording_meta.json"),
            {"case_id": "good_case", "target_fps": 30, "record_start_media_time": 10.0},
        )
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s",
                "run_index": 1,
                "cases": [
                    {"case_id": "bad_case", "status": "failed", "exit_code": "N/A"},
                    {
                        "case_id": "good_case",
                        "exit_code": 0,
                        "video": "cases/good_case/video.mp4",
                        "recording_meta": "cases/good_case/recording_meta.json",
                    },
                ],
            },
        )

        with mock.patch.dict(os.environ, {"AUTO_REFINE_QUEUE_ROOT": os.path.join(tmp, "queues")}):
            proc = run_cli("autorefine.py", "capture", "slice", "--run-dir", run_dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plan = read_json(os.path.join(run_dir, "audit_plan.json"))
        self.assertEqual(plan["case_count"], 1)
        self.assertEqual(plan["jobs"][0]["case_ids"], ["good_case"])
