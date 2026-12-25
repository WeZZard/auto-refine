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
            )
            self.assertFalse(res_noprobe["ok"])
            self.assertEqual(res_noprobe["failure_reason"], "hardware_input_unavailable")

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
                {"type": "probe_init", "media_time": 100.0},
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
        res_ok = check_input_events(valid_events, probe_jsonl_path=probe_file)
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
        res_bad = check_input_events(bad_events, probe_jsonl_path=probe_file)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["failure_reason"], "hardware_input_unavailable")

    def test_xcuitest_keys_are_accepted(self) -> None:
        tmp = make_temp_dir(self)
        probe_file = write_jsonl(
            os.path.join(tmp, "probe.jsonl"),
            [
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
        res = check_input_events(events_file, probe_jsonl_path=probe_file)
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

    def test_integrity_check_rejects_stale_generation_and_duplicate_manifest_identities(self) -> None:
        from _autorefine.slicer import CaptureIntegrityVerifier, RunManifestStore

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
                        "capture_generation": 4,
                    }
                ],
            },
        )
        ok_events = write_jsonl(
            os.path.join(run_dir, "cases", "c1", "ok.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )

        # Simulate a replacement recording advancing capture_generation 4 -> 5 while check_input_events is running.
        real_parse = CaptureIntegrityVerifier._parse_input_events
        bumped = {"done": False}

        def _bump_generation_mid_check(path: str):
            res = real_parse(path)
            if not bumped["done"]:
                bumped["done"] = True
                RunManifestStore(run_dir).record_case({"case_id": "c1", "exit_code": 0})
            return res

        with mock.patch.object(CaptureIntegrityVerifier, "_parse_input_events", side_effect=_bump_generation_mid_check):
            out = check_input_events(ok_events, run_dir=run_dir, case_id="c1")

        self.assertTrue(bumped["done"])
        self.assertFalse(out["ok"], f"Stale generation check must fail instead of passing: {out}")
        self.assertEqual(out["failure_reason"], "stale_capture_generation")
        latest_case = read_json(manifest_path)["cases"][0]
        self.assertEqual(latest_case["capture_generation"], 5)
        self.assertNotEqual(latest_case.get("integrity_verified"), True)

        # Duplicate canonical identities (0 and "0") must be rejected instead of silently updating both.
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
        self.assertEqual(case_entry.get("status"), "recording_in_progress")

    def test_rerecording_invalidation_advances_generation_and_blocks_late_or_legacy_verification(self) -> None:
        from _autorefine.slicer import CaptureIntegrityVerifier, RunManifestStore

        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [{"case_id": "c1", "exit_code": 0, "capture_generation": 1}],
            },
        )
        ok_events = write_jsonl(
            os.path.join(run_dir, "cases", "c1", "ok.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )

        # Invalidate case mid-check; late check must NOT restore integrity_verified=True on recording_in_progress!
        real_parse = CaptureIntegrityVerifier._parse_input_events
        inv = {"done": False}

        def _invalidate_mid_check(path: str):
            res = real_parse(path)
            if not inv["done"]:
                inv["done"] = True
                RunManifestStore(run_dir).invalidate_case_for_rerecording("c1")
            return res

        with mock.patch.object(CaptureIntegrityVerifier, "_parse_input_events", side_effect=_invalidate_mid_check):
            out = check_input_events(ok_events, run_dir=run_dir, case_id="c1")

        self.assertTrue(inv["done"])
        self.assertFalse(out["ok"], f"Late check must fail after recording invalidation: {out}")
        case_after = read_json(manifest_path)["cases"][0]
        self.assertGreater(case_after["capture_generation"], 1)
        self.assertFalse(case_after.get("integrity_verified"))

        # Legacy entry with absent capture_generation (None) must NOT bless a newer generation=1 recording.
        legacy_run = os.path.join(tmp, "run-legacy")
        legacy_manifest = write_json(
            os.path.join(legacy_run, "run_manifest.json"),
            {"session_id": "s1", "run_index": 1, "cases": [{"case_id": "c1", "exit_code": 0}]},
        )
        legacy_events = write_jsonl(
            os.path.join(legacy_run, "cases", "c1", "ok.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )
        swapped_legacy = {"done": False}

        def _replace_legacy_with_gen1(path: str):
            res = real_parse(path)
            if not swapped_legacy["done"]:
                swapped_legacy["done"] = True
                RunManifestStore(legacy_run).record_case({"case_id": "c1", "exit_code": 0})
            return res

        with mock.patch.object(CaptureIntegrityVerifier, "_parse_input_events", side_effect=_replace_legacy_with_gen1):
            legacy_out = check_input_events(legacy_events, run_dir=legacy_run, case_id="c1")
        self.assertTrue(swapped_legacy["done"])
        self.assertFalse(legacy_out["ok"], f"Legacy unversioned check blessed new generation 1: {legacy_out}")
        self.assertNotEqual(read_json(legacy_manifest)["cases"][0].get("integrity_verified"), True)

    def test_slice_case_failure_preserves_existing_slices_on_disk(self) -> None:
        from _autorefine.slicer import CaseSlicer, DecodedFrameRow, VideoFrameTable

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

        fake_table = VideoFrameTable(rows=[DecodedFrameRow(index=0, pts_sec=0.0)])
        slicer = CaseSlicer(run_dir)
        with (
            mock.patch.object(VideoFrameTable, "from_video", return_value=fake_table),
            mock.patch.object(VideoFrameTable, "extract_coded_frame_set", side_effect=RuntimeError("ffmpeg decode failed")),
        ):
            with self.assertRaises(RuntimeError):
                slicer._slice_case(
                    {"case_id": "c1", "video": "cases/c1/video.mp4", "recording_meta": "cases/c1/recording_meta.json"},
                    hard_max_frames_per_window=10, overlap_frames=0, skip_extract=False,
                    min_update_window_sec=0.0, filter_micro_update_windows=False, dedup_static_holds=False,
                )

        self.assertTrue(os.path.isfile(existing_png), "Failed slice extraction destroyed previously usable slices")

    def test_absent_case_check_cannot_bless_newly_recorded_case_and_multi_case_slice_failure_preserves_plan_and_slices(self) -> None:
        from _autorefine.slicer import CaptureIntegrityVerifier, CaseSlicer, DecodedFrameRow, RunManifestStore, VideoFrameTable

        # 1. H-03: Check started against an empty manifest (absent case) must NOT bless a case created mid-check.
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-absent")
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {"session_id": "s1", "run_index": 1, "cases": []},
        )
        ok_events = write_jsonl(
            os.path.join(run_dir, "cases", "c1", "ok.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )
        real_parse = CaptureIntegrityVerifier._parse_input_events
        created = {"done": False}

        def _create_case_mid_check(path: str):
            res = real_parse(path)
            if not created["done"]:
                created["done"] = True
                RunManifestStore(run_dir).record_case({"case_id": "c1", "exit_code": 0})
            return res

        with mock.patch.object(CaptureIntegrityVerifier, "_parse_input_events", side_effect=_create_case_mid_check):
            out = check_input_events(ok_events, run_dir=run_dir, case_id="c1")
        self.assertTrue(created["done"])
        self.assertFalse(out["ok"], f"Check started against absent case blessed newly recorded case: {out}")
        self.assertNotEqual(read_json(manifest_path)["cases"][0].get("integrity_verified"), True)

        # 2. M-02: Multi-case prepare_audit_jobs failure on case B must preserve case A's prior slices on disk,
        #    and an empty decoded frame table must remove stale slices for that case.
        run_multi = os.path.join(tmp, "run-multi")
        old_a_png = os.path.join(run_multi, "slices", "case_a", "visual", "frame_00099.png")
        os.makedirs(os.path.dirname(old_a_png), exist_ok=True)
        with open(old_a_png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nOLD_A")
        vid_a = os.path.join(run_multi, "cases", "case_a", "video.mp4")
        os.makedirs(os.path.dirname(vid_a), exist_ok=True)
        with open(vid_a, "wb") as fh:
            fh.write(b"fake_a")
        write_json(os.path.join(run_multi, "cases", "case_a", "recording_meta.json"), {"case_id": "case_a", "target_fps": 30})
        write_json(
            os.path.join(run_multi, "run_manifest.json"),
            {
                "session_id": "s1", "run_index": 1,
                "cases": [
                    {"case_id": "case_a", "video": "cases/case_a/video.mp4", "recording_meta": "cases/case_a/recording_meta.json", "exit_code": 0},
                    {"case_id": "case_b", "video": "cases/case_b/missing.mp4", "exit_code": 0},
                ],
            },
        )
        fake_table = VideoFrameTable(rows=[DecodedFrameRow(index=0, pts_sec=0.0)])

        def _fake_extract_pool(_video: str, out_dir: str, coded_indices: object) -> dict[int, str]:
            os.makedirs(out_dir, exist_ok=True)
            p = os.path.join(out_dir, "pool_00001.png")
            with open(p, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\nNEW_A")
            return {0: p}

        with (
            mock.patch.object(VideoFrameTable, "from_video", return_value=fake_table),
            mock.patch.object(VideoFrameTable, "extract_coded_frame_set", side_effect=_fake_extract_pool),
        ):
            with self.assertRaises(FileNotFoundError):
                CaseSlicer(run_multi).prepare_audit_jobs()
        self.assertTrue(os.path.isfile(old_a_png), "Failed case B left case A's previous slices overwritten before plan commit")

        # Empty decoded frame table on a single-case run must clean up stale slice PNGs.
        write_json(
            os.path.join(run_multi, "run_manifest.json"),
            {
                "session_id": "s1", "run_index": 1,
                "cases": [
                    {"case_id": "case_a", "video": "cases/case_a/video.mp4", "recording_meta": "cases/case_a/recording_meta.json", "exit_code": 0},
                ],
            },
        )
        with mock.patch.object(VideoFrameTable, "from_video", return_value=VideoFrameTable(rows=[])):
            CaseSlicer(run_multi).prepare_audit_jobs()
        self.assertFalse(os.path.exists(old_a_png), "Empty decoded frame table left stale slice PNGs behind")

    def test_missing_manifest_check_plan_enospc_rollback_and_macos_bootstrapping_cli_exit(self) -> None:
        import errno
        from _autorefine import capture as capture_mod, slicer as slicer_mod
        from _autorefine.slicer import CaptureIntegrityVerifier, CaseSlicer, RunManifestStore, VideoFrameTable

        tmp = make_temp_dir(self)

        # 1. Initially nonexistent run_manifest.json must still pin absence so a mid-check record_case() is rejected.
        run_missing = os.path.join(tmp, "run-missing-manifest")
        ok_events = write_jsonl(
            os.path.join(run_missing, "cases", "c1", "ok.jsonl"),
            [{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )
        real_parse = CaptureIntegrityVerifier._parse_input_events
        created = {"done": False}

        def _create_manifest_and_case_mid_check(path: str):
            res = real_parse(path)
            if not created["done"]:
                created["done"] = True
                RunManifestStore(run_missing).record_case({"case_id": "c1", "exit_code": 0})
            return res

        with mock.patch.object(CaptureIntegrityVerifier, "_parse_input_events", side_effect=_create_manifest_and_case_mid_check):
            out = check_input_events(ok_events, run_dir=run_missing, case_id="c1")
        self.assertTrue(created["done"])
        self.assertFalse(out["ok"], f"Check started with no manifest blessed newly created case: {out}")
        self.assertEqual(out.get("failure_reason"), "stale_capture_generation")
        self.assertNotEqual(read_json(os.path.join(run_missing, "run_manifest.json"))["cases"][0].get("integrity_verified"), True)

        # 2. Failing save_json(audit_plan.json) with ENOSPC on empty decoded table must preserve previous PNG slices.
        run_enospc = os.path.join(tmp, "run-enospc")
        old_png = os.path.join(run_enospc, "slices", "case_a", "visual", "frame_00001.png")
        os.makedirs(os.path.dirname(old_png), exist_ok=True)
        with open(old_png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\nPREV")
        old_plan_path = write_json(
            os.path.join(run_enospc, "audit_plan.json"),
            {"jobs": [{"frames": [old_png]}]},
        )
        vid_a = os.path.join(run_enospc, "cases", "case_a", "video.mp4")
        os.makedirs(os.path.dirname(vid_a), exist_ok=True)
        with open(vid_a, "wb") as fh:
            fh.write(b"fake_a")
        write_json(os.path.join(run_enospc, "cases", "case_a", "recording_meta.json"), {"case_id": "case_a", "target_fps": 30})
        write_json(
            os.path.join(run_enospc, "run_manifest.json"),
            {
                "session_id": "s1", "run_index": 1,
                "cases": [{"case_id": "case_a", "video": "cases/case_a/video.mp4", "recording_meta": "cases/case_a/recording_meta.json", "exit_code": 0}],
            },
        )
        real_save_json = slicer_mod.save_json

        def _fail_plan_enospc(path: str, payload: object) -> None:
            if os.path.abspath(path) == os.path.abspath(old_plan_path):
                raise OSError(errno.ENOSPC, "No space left on device", path)
            real_save_json(path, payload)

        with (
            mock.patch.object(VideoFrameTable, "from_video", return_value=VideoFrameTable(rows=[])),
            mock.patch.object(slicer_mod, "save_json", side_effect=_fail_plan_enospc),
        ):
            with self.assertRaises(OSError):
                CaseSlicer(run_enospc).prepare_audit_jobs()
        self.assertTrue(os.path.isfile(old_png), "Previous slice PNG was deleted before audit_plan.json commit succeeded")

        # 3. capture macos init-session against a bootstrapping session dir must return exit 2 cleanly (no uncaught RuntimeError).
        boot_sdir = os.path.join(tmp, "bootstrapping_session")
        os.makedirs(boot_sdir, exist_ok=True)
        with open(os.path.join(boot_sdir, ".bootstrapping"), "w", encoding="utf-8") as fh:
            fh.write("pid=1\n")
        rc = capture_mod.macos_cli_main(["init-session", "--task", "test", "--product", "Test", "--session-dir", boot_sdir])
        self.assertEqual(rc, 2)
