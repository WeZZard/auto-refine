"""Unit tests for fail-closed capture input-event verification."""

from __future__ import annotations

import os
import threading
import unittest
from unittest import mock

from _autorefine.slicer import check_input_events
from _autorefine.capture import ProbeToolchain
from tests.support.files import make_temp_dir, read_json, write_json, write_jsonl, write_text


class InputIntegrityTests(unittest.TestCase):
    def test_missing_setup_only_or_failed_input_logs_fail_closed(self) -> None:
        tmp = make_temp_dir(self)

        with self.subTest("missing_input_events"):
            res_missing = check_input_events(os.path.join(tmp, "nope.jsonl"))
            self.assertFalse(res_missing["ok"])
            self.assertEqual(res_missing["failure_reason"], "hardware_input_unavailable")

        with self.subTest("setup_only_without_test_events"):
            setup_only = write_jsonl(
                os.path.join(tmp, "setup_only.jsonl"),
                [{"t": 1.0, "phase": "setup", "class": "pointer", "path": "hardware", "target": "front", "result": "ok"}],
            )
            res_setup = check_input_events(setup_only)
            self.assertFalse(res_setup["ok"])
            self.assertEqual(res_setup["failure_reason"], "hardware_input_unavailable")

        with self.subTest("missing_requested_probe_jsonl"):
            valid_ev = write_jsonl(
                os.path.join(tmp, "valid_ev.jsonl"),
                [{"t": 1.0, "phase": "test", "class": "pointer", "path": "hardware", "target": "btn", "result": "ok"}],
            )
            res_noprobe = check_input_events(
                valid_ev,
                probe_jsonl_path=os.path.join(tmp, "missing_probe.jsonl"),
                app_bundle_id="example.Notes",
            )
            self.assertFalse(res_noprobe["ok"])
            self.assertEqual(res_noprobe["failure_reason"], "probe_identity_unverified")
            self.assertIn("missing_probe.jsonl", res_noprobe["violations"][0])

        with self.subTest("failed_driver_result"):
            err_ev = write_jsonl(
                os.path.join(tmp, "err_ev.jsonl"),
                [
                    {
                        "t": 1.0,
                        "phase": "test",
                        "class": "pointer",
                        "path": "browser",
                        "target": "btn",
                        "result": {"error": "Element not clickable"},
                    }
                ],
            )
            res_err = check_input_events(err_ev)
            self.assertFalse(res_err["ok"])
            self.assertEqual(res_err["failure_reason"], "hardware_input_unavailable")

    def test_accessibility_pointer_in_test_phase_fails_closed(self) -> None:
        tmp = make_temp_dir(self)
        probe_file = write_jsonl(
            os.path.join(tmp, "probe.jsonl"),
            [
                {"type": "probe_init", "bundle_id": "example.Notes", "process": "Notes", "media_time": 100.0},
                {"type": "window_start", "window_id": 1, "media_time": 105.0, "reason": "mouse"},
                {
                    "type": "window_end",
                    "window_id": 1,
                    "start_media_time": 105.0,
                    "end_media_time": 105.4,
                    "reasons": ["mouse"],
                },
            ],
        )
        valid_events = write_jsonl(
            os.path.join(tmp, "valid_events.jsonl"),
            [
                {
                    "t": 101.0,
                    "phase": "setup",
                    "class": "pointer",
                    "path": "accessibility",
                    "target": "bring_to_front",
                    "result": "ok",
                },
                {
                    "t": 105.1,
                    "phase": "test",
                    "class": "pointer",
                    "path": "hardware",
                    "target": "click(320,240)",
                    "result": "ok",
                },
                {
                    "t": 106.0,
                    "phase": "test",
                    "class": "typing_text",
                    "path": "accessibility",
                    "target": "Search field",
                    "result": "ok",
                },
            ],
        )
        res_ok = check_input_events(valid_events, probe_jsonl_path=probe_file, app_bundle_id="example.Notes")
        self.assertTrue(res_ok["ok"], res_ok["violations"])

        bad_events = write_jsonl(
            os.path.join(tmp, "bad_events.jsonl"),
            [
                {
                    "t": 105.1,
                    "phase": "test",
                    "class": "pointer",
                    "path": "accessibility",
                    "target": "AXPress button",
                    "result": "ok",
                }
            ],
        )
        res_bad = check_input_events(bad_events, probe_jsonl_path=probe_file, app_bundle_id="example.Notes")
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["failure_reason"], "hardware_input_unavailable")

    def test_xcuitest_keys_are_accepted(self) -> None:
        tmp = make_temp_dir(self)
        probe_file = write_jsonl(
            os.path.join(tmp, "probe.jsonl"),
            [
                {"type": "probe_init", "bundle_id": "example.Notes", "process": "Notes", "media_time": 49.0},
                {"type": "window_start", "window_id": 1, "media_time": 50.0, "reason": "touch"},
                {
                    "type": "window_end",
                    "window_id": 1,
                    "start_media_time": 50.0,
                    "end_media_time": 50.3,
                    "reasons": ["touch", "uiview_anim"],
                },
            ],
        )
        events_file = write_jsonl(
            os.path.join(tmp, "input_events.jsonl"),
            [{"t": 50.1, "phase": "test", "class": "keys", "path": "xcuitest", "target": "Return", "result": "ok"}],
        )
        res = check_input_events(events_file, probe_jsonl_path=probe_file, app_bundle_id="example.Notes")
        self.assertTrue(res["ok"], res["violations"])
        self.assertIsNone(res["failure_reason"])
        self.assertEqual(res["test_events"], 1)

    def test_typed_driver_results_accept_ok_dicts_and_reject_explicit_failures(self) -> None:
        tmp = make_temp_dir(self)
        ok_events = write_jsonl(
            os.path.join(tmp, "ok_dict_results.jsonl"),
            [
                {"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "a", "result": {"ok": True}},
                {"t": 2.0, "phase": "test", "class": "pointer", "path": "browser", "target": "b", "result": {"success": True}},
                {"t": 3.0, "phase": "test", "class": "pointer", "path": "browser", "target": "c", "result": True},
            ],
        )
        res_ok = check_input_events(ok_events)
        self.assertTrue(res_ok["ok"], res_ok["violations"])
        self.assertIsNone(res_ok["failure_reason"])
        self.assertEqual(res_ok["test_events"], 3)

        bad_results = [
            {"status": "failed"},
            {"status": "error"},
            {"ok": False},
            {"success": False},
            "",
            "   ",
            "error: timed out",
            False,
            None,
        ]
        for idx, bad_res in enumerate(bad_results):
            with self.subTest(bad_result=bad_res):
                bad_file = write_jsonl(
                    os.path.join(tmp, f"bad_{idx}.jsonl"),
                    [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": bad_res}],
                )
                res_bad = check_input_events(bad_file)
                self.assertFalse(res_bad["ok"])
                self.assertEqual(res_bad["failure_reason"], "hardware_input_unavailable")

    def test_check_input_events_updates_manifest_with_numeric_zero_case_id(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {"session_id": "s1", "run_index": 1, "cases": [{"case_id": 0, "exit_code": 0, "integrity_verified": True}]},
        )
        bad_events = write_jsonl(
            os.path.join(run_dir, "cases", "0", "bad.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": False}}],
        )
        res_bad = check_input_events(bad_events, run_dir=run_dir, case_id="0")
        self.assertFalse(res_bad["ok"])
        after_bad = read_json(manifest_path)["cases"][0]
        self.assertEqual(after_bad["status"], "failed")
        self.assertFalse(after_bad["integrity_verified"])

        write_json(
            manifest_path,
            {"session_id": "s1", "run_index": 1, "cases": [{"case_id": 0, "exit_code": 0}]},
        )
        ok_events = write_jsonl(
            os.path.join(run_dir, "cases", "0", "ok.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )
        res_ok = check_input_events(ok_events, run_dir=run_dir, case_id="0")
        self.assertTrue(res_ok["ok"])
        after_ok = read_json(manifest_path)["cases"][0]
        self.assertTrue(after_ok["inputs_check_passed"])
        self.assertTrue(after_ok["integrity_verified"])

    def test_rerecording_numeric_zero_case_replaces_prior_entry_and_clears_verification(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        case_dir = os.path.join(run_dir, "cases", "0")
        os.makedirs(case_dir, exist_ok=True)
        video_path = write_text(os.path.join(case_dir, "video.mp4"), "nonempty-video")
        meta_path = os.path.join(case_dir, "recording_meta.json")
        probe_path = os.path.join(case_dir, "probe.jsonl")
        test_log_path = write_text(os.path.join(case_dir, "test.log"), "failed run")
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [{"case_id": 0, "exit_code": 0, "integrity_verified": True}],
            },
        )
        ctx = {
            "run_abs": os.path.abspath(run_dir),
            "case_slug": "0",
            "case_dir": case_dir,
            "video_path": video_path,
            "meta_path": meta_path,
            "probe_log_path": probe_path,
            "test_log_path": test_log_path,
        }
        ProbeToolchain.finalize_case_recording(
            ctx=ctx,
            platform="macos",
            udid="native-sck",
            cmd_rc=1,
            probe_active=False,
            probe_mode="off",
            probe_err_hint="",
            empty_video_detail="",
            rec_meta_fields={"record_start_media_time": 10.0},
        )
        cases = read_json(manifest_path)["cases"]
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0]["case_id"], "0")
        self.assertEqual(cases[0]["exit_code"], 1)
        self.assertNotEqual(cases[0].get("integrity_verified"), True)

    def test_passing_integrity_check_cannot_overwrite_prior_failure_on_same_case(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [
                    {
                        "case_id": "c1",
                        "exit_code": 0,
                        "status": "failed",
                        "failure_reason": "capture_stale",
                        "integrity_verified": False,
                    }
                ],
            },
        )
        ok_events = write_jsonl(
            os.path.join(run_dir, "cases", "c1", "ok.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )
        check_input_events(ok_events, run_dir=run_dir, case_id="c1")
        case = read_json(manifest_path)["cases"][0]
        self.assertEqual(case["status"], "failed")
        self.assertEqual(case["failure_reason"], "capture_stale")
        self.assertFalse(case["integrity_verified"])

    def test_duplicate_manifest_identities_are_rejected(self) -> None:
        from _autorefine.slicer import RunManifestStore

        tmp = make_temp_dir(self)
        dup_run = os.path.join(tmp, "run-dup")
        write_json(
            os.path.join(dup_run, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [
                    {"case_id": 0, "exit_code": 0, "capture_generation": 1},
                    {"case_id": "0", "exit_code": 0, "capture_generation": 1},
                ],
            },
        )
        with self.assertRaisesRegex(ValueError, "Duplicate canonical case_id"):
            RunManifestStore(dup_run).record_integrity_check("0", check_key="inputs_check_passed")

    def test_reset_case_artifacts_invalidates_manifest_and_clears_stale_slices_and_events(self) -> None:
        from _autorefine.capture import ProbeToolchain

        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        case_dir = os.path.join(run_dir, "cases", "c1")
        stale_slice = os.path.join(run_dir, "slices", "c1", "window_99", "frame_00001.png")
        os.makedirs(os.path.dirname(stale_slice), exist_ok=True)
        os.makedirs(case_dir, exist_ok=True)
        with open(stale_slice, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        settle_png = os.path.join(case_dir, "settle_check.png")
        with open(settle_png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n")
        input_jsonl = write_jsonl(os.path.join(case_dir, "input_events.jsonl"), [{"t": 1.0}])
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [
                    {
                        "case_id": "c1",
                        "exit_code": 0,
                        "capture_generation": 2,
                        "integrity_verified": True,
                        "inputs_check_passed": True,
                        "stale_check_passed": True,
                    }
                ],
            },
        )

        ctx = {
            "run_abs": run_dir,
            "case_slug": "c1",
            "case_dir": case_dir,
            "video_path": os.path.join(case_dir, "video.mp4"),
            "meta_path": os.path.join(case_dir, "recording_meta.json"),
            "probe_log_path": os.path.join(case_dir, "probe.jsonl"),
        }
        ProbeToolchain.reset_case_artifacts(ctx)

        self.assertFalse(os.path.exists(stale_slice), "Stale slices from prior recording must be cleared on reset")
        self.assertFalse(os.path.exists(settle_png), "Stale settle_check.png must be cleared on reset")
        self.assertFalse(os.path.exists(input_jsonl), "Stale input_events.jsonl must be cleared on reset")
        case_entry = read_json(manifest_path)["cases"][0]
        self.assertFalse(case_entry.get("integrity_verified"))
        self.assertGreater(case_entry.get("capture_generation", 0), 2)

    def test_slice_case_failure_preserves_existing_slices_and_empty_table_clears_stale_slices(self) -> None:
        from _autorefine.slicer import CaseSlicer, VideoFrameTable

        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        existing_png = os.path.join(run_dir, "slices", "c1", "visual", "frame_00001.png")
        os.makedirs(os.path.dirname(existing_png), exist_ok=True)
        with open(existing_png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nOLD")
        vid = os.path.join(run_dir, "cases", "c1", "video.mp4")
        os.makedirs(os.path.dirname(vid), exist_ok=True)
        with open(vid, "wb") as fh:
            fh.write(b"fake")
        write_json(os.path.join(run_dir, "cases", "c1", "recording_meta.json"), {"case_id": "c1", "target_fps": 30})
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1", "run_index": 1,
                "cases": [
                    {"case_id": "c1", "video": "cases/c1/video.mp4", "recording_meta": "cases/c1/recording_meta.json", "exit_code": 0},
                ],
            },
        )

        fake_table = VideoFrameTable(rows=[{"index": 0, "pts_sec": 0.0, "pict_type": "I"}])
        slicer = CaseSlicer(run_dir)
        with (
            mock.patch.object(VideoFrameTable, "from_video", return_value=fake_table),
            mock.patch.object(VideoFrameTable, "extract_coded_frame_set", side_effect=RuntimeError("ffmpeg decode failed")),
        ):
            with self.assertRaises(RuntimeError):
                slicer.prepare_audit_jobs()
        self.assertTrue(os.path.isfile(existing_png), "Failed slice extraction destroyed previously usable slices")

        with mock.patch.object(VideoFrameTable, "from_video", return_value=VideoFrameTable(rows=[])):
            slicer.prepare_audit_jobs()
        self.assertFalse(os.path.exists(existing_png), "Empty decoded frame table left stale slice PNGs behind")


if __name__ == "__main__":
    unittest.main()
