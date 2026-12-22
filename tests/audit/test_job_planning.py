"""Unit tests for paired and single-app audit job planning and frame staging."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.audit import prepare_pair_jobs
from _autorefine.capture import prepare_audit_jobs
from _autorefine.session import record_round_state
from tests.support.builders import SessionBuilder, controller_args
from tests.support.files import read_json, write_json, write_jsonl, write_text
from tests.support.media import make_mp4, make_png


class JobPlanningTests(unittest.TestCase):
    def test_native_hyphenated_case_ids_resolve_app_frames(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", ui_technology="AppKit")

        src_caps = sb.path("session", "product-a", "captures")
        open_before = sb.png("session", "product-a", "captures", "panel_open", "open_click", "before.png", color="green")
        open_settled = sb.png("session", "product-a", "captures", "panel_open", "open_click", "settled.png", color="green")
        write_json(
            os.path.join(src_caps, "panel_open", "open_click", "motion.json"),
            {"input_id": "open_click", "frames": ["before.png", "settled.png"], "animations": []},
        )

        run_dir = sb.path("session", "run-1")
        sb.png("session", "run-1", "slices", "panel-open", "window_1", "frame_00000.png", color="blue")
        sb.png("session", "run-1", "slices", "panel-open", "window_1", "frame_00010.png", color="blue")
        write_json(
            os.path.join(run_dir, "cases", "panel-open", "recording_meta.json"),
            {"case_id": "panel-open", "target_fps": 60, "record_start_media_time": 100.0},
        )
        write_jsonl(
            os.path.join(run_dir, "cases", "panel-open", "input_events.jsonl"),
            [{"t": 100.05, "phase": "test", "class": "pointer", "path": "hardware", "target": "open", "result": "ok"}],
        )
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [{"case_id": "panel-open", "raw_case_id": "panel_open", "exit_code": 0, "integrity_verified": True}],
            },
        )

        sb.behavior(
            sdir,
            "open_beh",
            scenario_id="panel_open",
            pair_id="open_click",
            frames=[open_before, open_settled],
            then_source="Panel slides in over 280 ms.",
        )
        plan = prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)
        self.assertEqual(plan["jobs"][0]["app_frame_count"], 2)

    def test_multi_input_scenario_selects_matching_input(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", ui_technology="AppKit")

        src_caps = sb.path("src")
        sb.png("src", "panel_open", "close_click", "before.png", color="red")
        sb.png("src", "panel_open", "close_click", "settled.png", color="red")
        write_json(
            os.path.join(src_caps, "panel_open", "close_click", "motion.json"),
            {"input_id": "close_click", "frames": ["before.png", "settled.png"], "animations": []},
        )

        open_before = sb.png("src", "panel_open", "open_click", "before.png", color="green")
        open_mid = sb.png("src", "panel_open", "open_click", "t_0100ms.png", color="green")
        open_settled = sb.png("src", "panel_open", "open_click", "settled.png", color="green")
        write_json(
            os.path.join(src_caps, "panel_open", "open_click", "motion.json"),
            {"input_id": "open_click", "frames": ["before.png", "t_0100ms.png", "settled.png"], "animations": []},
        )

        app_caps = sb.path("app")
        sb.png("app", "panel_open", "open_click", "settled.png", color="blue")

        sb.behavior(
            sdir,
            "open_beh",
            scenario_id="panel_open",
            pair_id="open_click",
            frames=[open_before, open_mid, open_settled],
            then_source="Panel slides in over 280 ms.",
        )
        plan = prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_captures_dir=app_caps)
        self.assertEqual(plan["jobs"][0]["source_frame_count"], 3)

    def test_zero_app_frames_fail_closed(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = sb.path("src")
        src_frame = sb.png("src", "panel_open.png", color="green")
        sb.behavior(sdir, "open_beh", scenario_id="panel_open", frames=[src_frame])

        empty_run = sb.path("run-2")
        os.makedirs(os.path.join(empty_run, "cases"), exist_ok=True)
        with self.assertRaisesRegex(ValueError, "Zero verified app frames"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=empty_run)

    def test_failed_manifest_cases_are_never_planned(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        run_dir = os.path.join(sdir, "run-1")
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

        native_summary = prepare_audit_jobs(run_dir=run_dir)
        self.assertEqual(native_summary["job_count"], 0)
        plan_native = read_json(os.path.join(run_dir, "audit_plan.json"))
        self.assertEqual(len(plan_native["jobs"]), 0)

        src_caps = os.path.join(sdir, "src")
        src_png = make_png(os.path.join(src_caps, "sc1.png"), color="green")
        sb.behavior(sdir, "b1", scenario_id="sc1", frames=[src_png])
        with self.assertRaisesRegex(ValueError, "Refusing to audit failed capture case"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)

    def test_native_source_run_frames_are_staged(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session(
            "session",
            source_kind="app",
            source_path=tmp,
            instructions=["Port Mac app to iPad."],
            target_platform="iPadOS",
            target_version="27",
            ui_technology="UIKit",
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
            scenario_id="home_open",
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
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        proto = write_text(sb.path("repo", "p.html"), "<h1>Hi</h1>")
        boot = sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "5",
            "--source-path", proto, "--source-kind", "html_wireframe",
            "--instruction", "Build macOS app.",
        )
        sdir = boot["session_dir"]
        src_caps, app_caps = sb.capture_dirs("sc1")
        sb.behavior(sdir, "b1", scenario_id="sc1", frames=[os.path.join(src_caps, "sc1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="app_00",
            judge2_verdict="implemented",
            judge2_note="app_00",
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
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = sb.path("src")
        src_frame = sb.png("src", "sc1.png", color="green")
        sb.behavior(sdir, "b1", scenario_id="sc1", frames=[src_frame])

        run_dir = sb.path("session", "run-1")
        sb.png("session", "run-1", "slices", "sc1", "window_1", "frame_00000.png", color="blue")
        write_json(
            os.path.join(run_dir, "cases", "sc1", "recording_meta.json"),
            {"case_id": "sc1", "target_fps": 60, "record_start_media_time": 10.0},
        )

        # Without run_manifest.json, bare slices/ and cases/ directories never resolve.
        with self.assertRaisesRegex(ValueError, "Zero verified app frames"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)

        # Manifest entries lacking integrity_verified=True fail closed.
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {"session_id": "s1", "run_index": 1, "cases": [{"case_id": "sc1", "exit_code": 0}]},
        )
        with self.assertRaisesRegex(ValueError, "Refusing to audit unverified capture case"):
            prepare_pair_jobs(session_dir=sdir, source_captures_dir=src_caps, app_run_dir=run_dir)

        # Slicing ignores unmanifested sibling case folders when run_manifest.json exists.
        orphan_dir = os.path.join(run_dir, "cases", "orphan_case")
        make_mp4(os.path.join(orphan_dir, "video.mp4"), "color=c=blue:s=160x120:r=30:d=0.3")
        write_json(os.path.join(orphan_dir, "recording_meta.json"), {"case_id": "orphan_case", "target_fps": 30})
        write_json(os.path.join(run_dir, "run_manifest.json"), {"session_id": "s1", "run_index": 1, "cases": []})
        sliced = prepare_audit_jobs(run_dir=run_dir)
        self.assertEqual(sliced["case_count"], 0)
