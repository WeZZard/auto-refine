"""Unit tests for paired and single-app audit job planning and frame staging (v2 edge-keyed)."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from _autorefine.audit import collect_native_run_frames, prepare_pair_jobs
from _autorefine.primitives import load_json
from _autorefine.slicer import RunManifestStore, is_failed_manifest_case, prepare_audit_jobs
from _autorefine.session import record_round_state
from tests.support.builders import SessionBuilder, controller_args
from tests.support.files import make_temp_dir, read_json, write_bytes, write_json, write_jsonl, write_text
from tests.support.media import make_png


class JobPlanningTests(unittest.TestCase):
    def test_native_case_must_keep_its_verified_generation_while_frames_are_collected(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session()
        sb.behavior(sdir, "panel", frames=[sb.png("src", "e1.png")])
        store = RunManifestStore(sb.path("run-1"))
        sb.png("run-1", "slices", "e1", "visual", "frame_00000.png", color="blue")
        meta = write_json(sb.path("run-1", "cases", "e1", "recording_meta.json"), {"target_fps": 30})

        def rerecord_during_collection(path: str) -> dict:
            data = load_json(path)
            if path == meta:
                self.assertTrue(store.invalidate_case_for_rerecording("e1"))
                if reverified:
                    self.assertTrue(store.record_integrity_check("e1", check_key="inputs_check_passed"))
            return data

        changed = r"(?i)(capture|recording).*changed|changed.*(capture|recording)"
        for option in ("app_run_dir", "app_captures_dir"):
            for reverified, reason in ((False, "failed capture case"), (True, changed)):
                with self.subTest(option=option, reverified=reverified):
                    store.record_case({"case_id": "e1", "exit_code": 0})
                    store.record_integrity_check("e1", check_key="inputs_check_passed")
                    with (
                        mock.patch("_autorefine.audit.load_json", side_effect=rerecord_during_collection),
                        self.assertRaisesRegex(ValueError, reason),
                    ):
                        prepare_pair_jobs(session_dir=sdir, source_captures_dir=sb.path("src"), **{option: store.run_dir})

    def test_native_hyphenated_case_ids_resolve_app_frames(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")

        src_caps = sb.path("session", "source", "captures")
        open_before = sb.png("session", "source", "captures", "e_panel_open", "before.png", color="green")
        open_settled = sb.png("session", "source", "captures", "e_panel_open", "settled.png", color="green")
        write_json(
            os.path.join(src_caps, "e_panel_open", "motion.json"),
            {"edge_id": "e_panel_open", "frames": ["before.png", "settled.png"], "animations": []},
        )

        run_dir = sb.path("session", "run-1")
        sb.png("session", "run-1", "slices", "e-panel-open", "window_1", "frame_00000.png", color="blue")
        sb.png("session", "run-1", "slices", "e-panel-open", "window_1", "frame_00010.png", color="blue")
        write_json(
            os.path.join(run_dir, "cases", "e-panel-open", "recording_meta.json"),
            {"case_id": "e-panel-open", "target_fps": 60, "record_start_media_time": 100.0},
        )
        write_jsonl(
            os.path.join(run_dir, "cases", "e-panel-open", "input_events.jsonl"),
            [{"t": 100.05, "phase": "test", "class": "pointer", "path": "hardware", "target": "open", "result": "ok"}],
        )
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [{"case_id": "e-panel-open", "raw_case_id": "e_panel_open", "exit_code": 0, "integrity_verified": True}],
            },
        )

        sb.behavior(
            sdir,
            "open_beh",
            edge_id="e_panel_open",
            frames=[open_before, open_settled],
            then_source="Panel slides in over 280 ms.",
        )
        plan = prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)
        self.assertEqual(plan["jobs"][0]["app_frame_count"], 2)

    def test_native_planning_rejects_a_raw_case_id_that_names_another_recording(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session()
        sb.behavior(sdir, "panel", edge_id="panel_open", frames=[sb.png("src", "panel_open.png")])
        sb.png("run-1", "slices", "panel-open", "visual", "frame_00000.png", color="blue")
        sb.png("run-1", "slices", "panel_open", "visual", "frame_00000.png", color="red")
        cases = [
            {"case_id": "panel-open", "raw_case_id": "panel_open", "exit_code": 0, "integrity_verified": True},
            {"case_id": "panel_open", "exit_code": 0, "integrity_verified": True},
        ]
        write_json(sb.path("run-1", "run_manifest.json"), {"session_id": "s1", "run_index": 1, "cases": cases})
        with self.assertRaisesRegex(ValueError, "(?i)ambiguous"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=sb.path("src"), app_run_dir=sb.path("run-1"))

    def test_multi_edge_capture_selects_matching_edge_folder(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")

        src_caps = sb.path("src")
        sb.png("src", "e_close", "before.png", color="red")
        sb.png("src", "e_close", "settled.png", color="red")
        write_json(
            os.path.join(src_caps, "e_close", "motion.json"),
            {"frames": ["before.png", "settled.png"]},
        )

        open_before = sb.png("src", "e_open", "before.png", color="green")
        open_mid = sb.png("src", "e_open", "t_0100ms.png", color="green")
        open_settled = sb.png("src", "e_open", "settled.png", color="green")
        write_json(
            os.path.join(src_caps, "e_open", "motion.json"),
            {"frames": ["before.png", "t_0100ms.png", "settled.png"]},
        )

        app_caps = sb.path("app")
        sb.png("app", "e_open", "settled.png", color="blue")

        sb.behavior(
            sdir,
            "open_beh",
            edge_id="e_open",
            frames=[open_before, open_mid, open_settled],
            then_source="Panel slides in over 280 ms.",
        )
        plan = prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_captures_dir=app_caps)
        self.assertEqual(plan["jobs"][0]["source_frame_count"], 3)

    def test_zero_app_frames_fail_closed(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = sb.path("src")
        src_frame = sb.png("src", "e1.png", color="green")
        sb.behavior(sdir, "open_beh", edge_id="e1", frames=[src_frame])

        empty_run = sb.path("run-2")
        os.makedirs(os.path.join(empty_run, "cases"), exist_ok=True)
        with self.assertRaisesRegex(ValueError, "Zero verified destination frames"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=empty_run)

    def test_failed_manifest_cases_are_never_planned(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        run_dir = os.path.join(sdir, "run-1")
        cdir = os.path.join(run_dir, "cases", "e1")
        make_png(os.path.join(cdir, "settle_check.png"), color="red")
        write_bytes(os.path.join(cdir, "video.mp4"), b"unreadable-failed-case-video")
        write_json(
            os.path.join(cdir, "recording_meta.json"),
            {"case_id": "e1", "target_fps": 30, "record_start_media_time": 10.0},
        )
        write_jsonl(os.path.join(cdir, "probe.jsonl"), [{"type": "probe_init", "media_time": 10.0}])
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s",
                "run_index": 1,
                "cases": [
                    {
                        "case_id": "e1",
                        "status": "failed",
                        "failure_reason": "hardware_input_unavailable",
                        "video": "cases/e1/video.mp4",
                        "recording_meta": "cases/e1/recording_meta.json",
                        "probe_log": "cases/e1/probe.jsonl",
                    }
                ],
            },
        )

        native_summary = prepare_audit_jobs(run_dir=run_dir)
        self.assertEqual(native_summary["job_count"], 0)
        plan_native = read_json(os.path.join(run_dir, "audit_plan.json"))
        self.assertEqual(len(plan_native["jobs"]), 0)

        src_caps = os.path.join(sdir, "src")
        src_png = make_png(os.path.join(src_caps, "e1.png"), color="green")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[src_png])
        with self.assertRaisesRegex(ValueError, "Refusing to audit failed capture case"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)

    def test_native_source_run_frames_are_staged(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session(
            "session",
            source_kind="product",
            source_paths=[tmp],
            instructions=["Port Mac app to iPad."],
            destination_platform="iPadOS",
            destination_version="27",
        )

        src_run = sb.path("src_run", "run-1")
        app_run = sb.path("app_run", "run-1")
        for rdir in (src_run, app_run):
            make_png(os.path.join(rdir, "slices", "home-open", "visual", "frame_00000.png"), color="green")
            write_json(
                os.path.join(rdir, "cases", "home-open", "recording_meta.json"),
                {"case_id": "home-open", "target_fps": 60, "record_start_media_time": 10.0},
            )
            write_json(
                os.path.join(rdir, "run_manifest.json"),
                {
                    "session_id": "x",
                    "run_index": 1,
                    "cases": [{"case_id": "home-open", "exit_code": 0, "integrity_verified": True}],
                },
            )

        sb.behavior(
            sdir,
            "b1",
            edge_id="home_open",
            frames=[os.path.join(src_run, "slices", "home-open", "visual", "frame_00000.png")],
            title="Home opens",
            given="Launch.",
            when="Start.",
            then_source="Home appears.",
        )
        plan = prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_run, app_run_dir=app_run)
        self.assertGreater(plan["jobs"][0]["source_frame_count"], 0)
        self.assertEqual(plan["jobs"][0]["app_frame_count"], 1)

    def test_regression_jobs_are_planned_before_target_rounds(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        proto = write_text(sb.path("repo", "p.html"), "<h1>Hi</h1>")
        boot = sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "5",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build macOS app.",
        )
        sdir = boot["session_dir"]
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        sb.pass_quality(sdir)
        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="destination_00",
            judge2_verdict="implemented",
            judge2_note="destination_00",
        )
        rc, _ = record_round_state(
            boot["state_path"],
            controller_args(
                "record-round",
                "--session-dir", sdir,
                "--wave", "1",
                "--round-id", "r1",
                "--status", "pass",
                "--duration-sec", "30",
            ),
        )
        self.assertEqual(rc, 0)

        reg_plan = prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_captures_dir=app_caps)
        self.assertTrue(reg_plan["regression_pass"])
        self.assertGreater(reg_plan["job_count"], 0)

    def test_unmanifested_or_unverified_native_cases_are_rejected(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = sb.path("src")
        src_frame = sb.png("src", "e1.png", color="green")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[src_frame])

        run_dir = sb.path("session", "run-1")
        sb.png("session", "run-1", "slices", "e1", "window_1", "frame_00000.png", color="blue")
        write_json(
            os.path.join(run_dir, "cases", "e1", "recording_meta.json"),
            {"case_id": "e1", "target_fps": 60, "record_start_media_time": 10.0},
        )

        with self.assertRaisesRegex(ValueError, "Zero verified destination frames"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)

        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {"session_id": "s1", "run_index": 1, "cases": [{"case_id": "e1", "exit_code": 0}]},
        )
        # Reject the case before attempting to parse even its recording metadata.
        write_text(os.path.join(run_dir, "cases", "e1", "recording_meta.json"), "invalid JSON")
        with self.assertRaisesRegex(ValueError, "Refusing to audit unverified capture case"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)

        orphan_dir = os.path.join(run_dir, "cases", "orphan_case")
        write_bytes(os.path.join(orphan_dir, "video.mp4"), b"unmanifested-orphan-video")
        write_json(os.path.join(orphan_dir, "recording_meta.json"), {"case_id": "orphan_case", "target_fps": 30})
        write_json(os.path.join(run_dir, "run_manifest.json"), {"session_id": "s1", "run_index": 1, "cases": []})
        sliced = prepare_audit_jobs(run_dir=run_dir)
        self.assertEqual(sliced["case_count"], 0)

    def test_non_numeric_exit_code_on_failed_case_does_not_block_healthy_cases(self) -> None:
        self.assertTrue(is_failed_manifest_case({"case_id": "bad_status", "status": "failed", "exit_code": "N/A"}))
        self.assertTrue(
            is_failed_manifest_case({"case_id": "bad_reason", "failure_reason": "timeout", "exit_code": "sigterm"})
        )
        self.assertTrue(
            is_failed_manifest_case({"case_id": "bad_integrity", "integrity_verified": False, "exit_code": "none"})
        )
        self.assertTrue(is_failed_manifest_case({"case_id": "malformed_exit", "exit_code": "N/A"}))

        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [{"case_id": "bad_case", "status": "failed", "exit_code": "N/A"}],
            },
        )
        with self.assertRaisesRegex(ValueError, "Refusing to audit failed capture case"):
            collect_native_run_frames(run_dir, "bad_case")

    def test_native_numeric_zero_case_id_resolves_verified_frames(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        make_png(os.path.join(run_dir, "slices", "0", "visual", "frame_00000.png"), color="blue")
        write_json(
            os.path.join(run_dir, "cases", "0", "recording_meta.json"),
            {"case_id": 0, "target_fps": 30, "record_start_media_time": 10.0},
        )
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [{"case_id": 0, "exit_code": 0, "integrity_verified": True}],
            },
        )
        frames, _ = collect_native_run_frames(run_dir, "0")
        self.assertEqual(len(frames), 1)
        self.assertTrue(frames[0][1].endswith("frame_00000.png"))

        write_json(
            manifest_path,
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [{"case_id": 0, "exit_code": 0, "integrity_verified": False}],
            },
        )
        with self.assertRaisesRegex(ValueError, "Refusing to audit failed capture case"):
            collect_native_run_frames(run_dir, "0")
