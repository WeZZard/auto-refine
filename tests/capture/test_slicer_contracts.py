"""Unit tests for slicer path resolution consistency and immutable VideoFrameTable snapshots."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from _autorefine.capture import ProbeToolchain
from _autorefine.slicer import VideoFrameTable, is_failed_manifest_case, prepare_audit_jobs
from tests.support.files import make_temp_dir, read_json, write_bytes, write_json, write_jsonl


class SlicerContractTests(unittest.TestCase):
    def test_prepare_and_probe_preflight_resolve_literal_tilde_directory_identically(self) -> None:
        tmp = make_temp_dir(self)
        fake_home = os.path.join(tmp, "fake_home")
        os.makedirs(fake_home, exist_ok=True)
        orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(tmp)

        literal_run = os.path.join(".", "~", "run-1")
        os.makedirs(os.path.join(literal_run, "cases"), exist_ok=True)
        write_json(
            os.path.join(literal_run, "run_manifest.json"),
            {"session_id": "s_tilde", "run_index": 1, "cases": []},
        )

        expected_abs = os.path.realpath(os.path.join(tmp, "~", "run-1"))
        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            probe_ctx = ProbeToolchain.preflight_case_workspace(
                "~/run-1", "c1", ["true"], None, False, lambda: {}
            )
            self.assertEqual(os.path.realpath(probe_ctx["run_abs"]), expected_abs)

            summary = prepare_audit_jobs("~/run-1", skip_extract=True)
            self.assertEqual(
                os.path.realpath(os.path.dirname(summary["audit_plan_path"])),
                expected_abs,
            )

    def test_interleaved_signals_keep_log_order_and_only_retain_their_own_micro_window(self) -> None:
        run = make_temp_dir(self)
        case = os.path.join(run, "cases", "panel")
        write_bytes(os.path.join(case, "video.mp4"), b"stub")
        write_json(os.path.join(case, "recording_meta.json"), {
            "target_fps": 10, "record_start_media_time": 10.0, "app_bundle_id": "example.Notes", "probe_process": "Notes",
        })
        write_jsonl(os.path.join(case, "probe.jsonl"), [
            {"type": "probe_init", "bundle_id": "example.Notes", "process": "Notes", "media_time": 10.0},
            {"type": "signal_change", "window_id": 9, "media_time": 10.3, "category": "touch", "active": 0},
            {"type": "signal_change", "window_id": 0, "media_time": 10.5, "category": "scroll", "active": 1},
            {"type": "signal_change", "window_id": "9", "media_time": 10.1, "category": "touch", "active": 1},
            {"type": "window_end", "window_id": 9, "start_media_time": 10.1, "end_media_time": 10.3},
            {"type": "window_end", "window_id": 0, "start_media_time": 10.5, "end_media_time": 10.51, "reasons": ["update"]},
            {"type": "window_end", "window_id": 8, "start_media_time": 10.8, "end_media_time": 10.81, "reasons": ["update"]},
        ])
        table = VideoFrameTable([{"index": i, "pts_sec": i / 10} for i in range(11)])
        with mock.patch.object(VideoFrameTable, "from_video", return_value=table):
            summary = prepare_audit_jobs(run, skip_extract=True)

        self.assertEqual(summary["filtered_micro_update_windows"], 1)
        jobs = read_json(summary["audit_plan_path"])["jobs"]
        (continuity,) = [job for job in jobs if job["check_type"] == "continuity_check"]
        milestones = {
            item["window_id"]: [(m["category"], m["active"], m["nearest_frame"]) for m in item["milestones"]]
            for item in continuity["items"]
        }
        self.assertEqual(milestones, {
            9: [("touch", 0, "frame_00003.png"), ("touch", 1, "frame_00001.png")],
            0: [("scroll", 1, "frame_00005.png")],
        })

    def test_failed_manifest_predicate_rejects_fractional_and_overflow_exit_codes(self) -> None:
        self.assertTrue(is_failed_manifest_case({"case_id": "frac_pos", "exit_code": 0.5}))
        self.assertTrue(is_failed_manifest_case({"case_id": "frac_neg", "exit_code": -0.125}))
        self.assertTrue(is_failed_manifest_case({"case_id": "huge", "exit_code": float("inf")}))
        self.assertTrue(is_failed_manifest_case({"case_id": "nan_ec", "exit_code": float("nan")}))
        self.assertFalse(is_failed_manifest_case({"case_id": "zero_int", "exit_code": 0}))
        self.assertFalse(is_failed_manifest_case({"case_id": "zero_str", "exit_code": "0"}))


if __name__ == "__main__":
    unittest.main()
