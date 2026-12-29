"""External CLI characterization tests for workspace staging, work queues, and audit rebasing."""

from __future__ import annotations

import os
import shutil
import tarfile
import unittest

from _autorefine.slicer import prepare_audit_jobs
from tests.support.files import make_temp_dir, read_json, read_text, write_json, write_jsonl, write_text
from tests.support.media import make_mp4
from tests.support.processes import run_cli, run_cli_json


class CaptureSubsystemContractTests(unittest.TestCase):
    def test_stage_workspace_pack_unpack_roundtrip_and_traversal_guard(self) -> None:
        tmp = make_temp_dir(self)
        src = os.path.join(tmp, "repo")
        os.makedirs(os.path.join(src, "Sources"), exist_ok=True)
        write_text(os.path.join(src, "Sources", "App.swift"), "struct App {}\n")

        archive = os.path.join(tmp, "stage.tar.gz")
        packed = run_cli_json("autorefine.py", "capture", "pack", "--repo", src, "--out", archive)
        self.assertTrue(os.path.isfile(archive))
        self.assertEqual(packed["archive_path"], os.path.abspath(archive))
        self.assertGreaterEqual(packed["file_count"], 1)

        dest = os.path.join(tmp, "unpacked")
        unpacked = run_cli_json("autorefine.py", "capture", "unpack", "--archive", archive, "--dest", dest)
        self.assertEqual(unpacked["extracted_count"], packed["file_count"])
        self.assertEqual(read_text(os.path.join(dest, "Sources", "App.swift")), "struct App {}\n")

        # Escaping symlink fails closed during pack
        os.symlink("/etc/hosts", os.path.join(src, "unsafe_link"))
        esc_proc = run_cli("autorefine.py", "capture", "pack", "--repo", src, "--out", os.path.join(tmp, "esc.tar.gz"))
        self.assertNotEqual(esc_proc.returncode, 0)
        self.assertIn("Symlink escapes root boundary", esc_proc.stderr + esc_proc.stdout)

        bad_tar = os.path.join(tmp, "bad.tar.gz")
        with tarfile.open(bad_tar, "w:gz") as tf:
            payload = os.path.join(tmp, "p.txt")
            write_text(payload, "evil")
            tf.add(payload, arcname="../escape.txt")
        proc = run_cli("autorefine.py", "capture", "unpack", "--archive", bad_tar, "--dest", os.path.join(tmp, "bad_dest"))
        self.assertNotEqual(proc.returncode, 0)

    def test_work_queue_host_id_run_and_status(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        old_root = os.environ.get("AUTO_REFINE_QUEUE_ROOT")
        os.environ["AUTO_REFINE_QUEUE_ROOT"] = qroot
        try:
            host = run_cli_json("autorefine.py", "work-queue", "host-id")
            self.assertTrue(host["host_id"])
            self.assertTrue(host["platform"])

            proc = run_cli("autorefine.py", "work-queue", "run", "--label", "echo check", "--", "python3", "-c", "print('hello_q')")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("hello_q", proc.stdout)

            fail_proc = run_cli("autorefine.py", "work-queue", "run", "--label", "fail check", "--", "python3", "-c", "import sys; sys.exit(7)")
            self.assertEqual(fail_proc.returncode, 7)

            st = run_cli_json("autorefine.py", "work-queue", "status")
            self.assertIn("queues", st)
            self.assertEqual(st["queues"][0]["queue"], "test")
            self.assertGreaterEqual(len(st["queues"][0]["items"]), 2)
        finally:
            if old_root is None:
                os.environ.pop("AUTO_REFINE_QUEUE_ROOT", None)
            else:
                os.environ["AUTO_REFINE_QUEUE_ROOT"] = old_root

    def test_prepare_audit_jobs_rebase_only_rewrites_frame_paths(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        cont_rel = os.path.join("slices", "open_sheet", "window_1", "frame_00000.png")
        vis_rel = os.path.join("slices", "open_sheet", "visual", "frame_00010.png")
        cont_abs = os.path.join(run_dir, cont_rel)
        vis_abs = os.path.join(run_dir, vis_rel)
        for p in (cont_abs, vis_abs):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            write_text(p, "stub")

        plan_path = os.path.join(run_dir, "audit_plan.json")
        write_json(
            plan_path,
            {
                "session_id": "s1",
                "run_index": 1,
                "run_dir": "/remote/vm/run-1",
                "jobs": [
                    {
                        "job_index": 1,
                        "job_id": "job_001_continuity_check",
                        "check_type": "continuity_check",
                        "dedicated_heavy_window": False,
                        "total_frames": 1,
                        "case_ids": ["open_sheet"],
                        "items": [
                            {
                                "item_id": "open_sheet:window_1",
                                "case_id": "open_sheet",
                                "check_type": "continuity_check",
                                "window_id": 1,
                                "frame_count": 1,
                                "frames": [
                                    {
                                        "frame_index": 0,
                                        "filename": "frame_00000.png",
                                        "path": "/remote/vm/run-1/" + cont_rel.replace(os.sep, "/"),
                                        "rel_path": cont_rel.replace(os.sep, "/"),
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "job_index": 2,
                        "job_id": "job_002_visual_check",
                        "check_type": "visual_check",
                        "dedicated_heavy_window": False,
                        "total_frames": 1,
                        "case_ids": ["open_sheet"],
                        "items": [
                            {
                                "item_id": "open_sheet:visual_settled",
                                "case_id": "open_sheet",
                                "check_type": "visual_check",
                                "frame_count": 1,
                                "frames": [
                                    {
                                        "frame_index": 10,
                                        "filename": "frame_00010.png",
                                        "path": "/remote/vm/run-1/" + vis_rel.replace(os.sep, "/"),
                                    }
                                ],
                            }
                        ],
                    },
                ],
            },
        )

        rebased = run_cli_json("autorefine.py", "capture", "slice", "--rebase-only", "--run-dir", run_dir)
        self.assertEqual(os.path.realpath(rebased["run_dir"]), os.path.realpath(run_dir))
        self.assertEqual(rebased["rebased_frames"], 2)
        self.assertEqual(rebased["job_count"], 2)
        saved = read_json(plan_path)
        self.assertEqual(
            os.path.realpath(saved["jobs"][0]["items"][0]["frames"][0]["path"]),
            os.path.realpath(cont_abs),
        )
        self.assertEqual(
            os.path.realpath(saved["jobs"][1]["items"][0]["frames"][0]["path"]),
            os.path.realpath(vis_abs),
        )
        self.assertEqual(
            saved["jobs"][1]["items"][0]["frames"][0]["rel_path"],
            vis_rel.replace(os.sep, "/"),
        )

    def test_prepare_audit_jobs_preserves_numeric_zero_case_id(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "s1", "run-1")
        cdir = os.path.join(run_dir, "cases", "0")
        make_mp4(os.path.join(cdir, "video.mp4"), "color=c=blue:s=160x120:r=30:d=0.3")
        write_json(
            os.path.join(cdir, "recording_meta.json"),
            {"case_id": 0, "target_fps": 30, "record_start_media_time": 10.0},
        )
        write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [
                    {
                        "case_id": 0,
                        "video": "cases/0/video.mp4",
                        "recording_meta": "cases/0/recording_meta.json",
                        "exit_code": 0,
                    }
                ],
            },
        )

        summary = prepare_audit_jobs(run_dir=run_dir, skip_extract=True)
        self.assertEqual(summary["case_count"], 1)
        self.assertGreaterEqual(summary["job_count"], 1)
        plan = read_json(os.path.join(run_dir, "audit_plan.json"))
        self.assertEqual(plan["jobs"][0]["case_ids"], ["0"])
        self.assertEqual(plan["jobs"][0]["items"][0]["case_id"], "0")

        ok_events = write_jsonl(
            os.path.join(cdir, "input_events.jsonl"),
            [{"t": 10.1, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": True}}],
        )
        check_res = run_cli_json(
            "autorefine.py", "capture",
            "check-inputs",
            "--input-events", ok_events,
            "--run-dir", run_dir,
            "--case-id", "0",
            expect_rc=0,
        )
        self.assertTrue(check_res["ok"])
        updated_case = read_json(os.path.join(run_dir, "run_manifest.json"))["cases"][0]
        self.assertTrue(updated_case["inputs_check_passed"])
        self.assertTrue(updated_case["integrity_verified"])

    def test_preview_matches_export_for_settled_frames_between_transitions(self) -> None:
        run_dir = os.path.join(make_temp_dir(self), "run-1")
        case_dir = os.path.join(run_dir, "cases", "panel")
        make_mp4(os.path.join(case_dir, "video.mp4"), "color=c=blue:s=160x120:r=10:d=2")
        write_json(
            os.path.join(case_dir, "recording_meta.json"),
            {"target_fps": 15, "record_start_media_time": 10.0, "app_bundle_id": "example.Notes", "probe_process": "Notes"},
        )
        write_jsonl(
            os.path.join(case_dir, "probe.jsonl"),
            [
                {"type": "probe_init", "bundle_id": "example.Notes", "process": "Notes", "media_time": 10.0},
                {"type": "window_end", "window_id": 1, "start_media_time": 10.8, "end_media_time": 11.0},
                {"type": "window_end", "window_id": 2, "start_media_time": 11.4, "end_media_time": 11.6},
            ],
        )

        preview = prepare_audit_jobs(run_dir, skip_extract=True)
        preview_jobs = read_json(preview["audit_plan_path"])["jobs"]
        self.assertFalse(os.path.exists(os.path.join(run_dir, "slices")))

        exported = prepare_audit_jobs(run_dir)
        jobs = read_json(exported["audit_plan_path"])["jobs"]
        self.assertEqual(jobs, preview_jobs)
        items = [item for job in jobs for item in job["items"]]
        (visual,) = [item for item in items if item["check_type"] == "visual_check"]

        # Before the first transition, halfway through the idle gap, and at the final window end.
        self.assertEqual(
            [(f["coded_index"], f["pts_sec"], f["frame_index"], f["filename"]) for f in visual["frames"]],
            [(7, 0.7, 10, "frame_00010.png"), (12, 1.2, 18, "frame_00018.png"), (16, 1.6, 24, "frame_00024.png")],
        )
        for frame in visual["frames"]:
            self.assertEqual(frame["rel_path"], "slices/panel/visual/" + frame["filename"])
        for item in items:
            for frame in item["frames"]:
                self.assertEqual(frame["path"], os.path.join(run_dir, frame["rel_path"]))
                self.assertTrue(os.path.isfile(frame["path"]), frame["path"])

    def test_rebase_rewrites_scheduler_emitted_plan_after_directory_move(self) -> None:
        tmp = make_temp_dir(self)
        guest_run = os.path.join(tmp, "guest", "s1", "run-1")
        host_run = os.path.join(tmp, "host", "s1", "run-1")
        cdir = os.path.join(guest_run, "cases", "open_sheet")
        make_mp4(os.path.join(cdir, "video.mp4"), "color=c=blue:s=160x120:r=30:d=0.3")
        write_json(
            os.path.join(cdir, "recording_meta.json"),
            {"case_id": "open_sheet", "target_fps": 30, "record_start_media_time": 10.0},
        )
        write_json(
            os.path.join(guest_run, "run_manifest.json"),
            {
                "session_id": "s1",
                "run_index": 1,
                "cases": [
                    {
                        "case_id": "open_sheet",
                        "video": "cases/open_sheet/video.mp4",
                        "recording_meta": "cases/open_sheet/recording_meta.json",
                        "exit_code": 0,
                    }
                ],
            },
        )
        summary = prepare_audit_jobs(run_dir=guest_run, skip_extract=False)
        self.assertGreaterEqual(summary["job_count"], 1)

        os.makedirs(os.path.dirname(host_run), exist_ok=True)
        shutil.move(guest_run, host_run)

        rebased = run_cli_json("autorefine.py", "capture", "slice", "--rebase-only", "--run-dir", host_run)
        self.assertEqual(os.path.realpath(rebased["run_dir"]), os.path.realpath(host_run))
        self.assertGreaterEqual(rebased["rebased_frames"], 1)

        plan = read_json(os.path.join(host_run, "audit_plan.json"))
        host_real = os.path.realpath(host_run)
        for job in plan["jobs"]:
            for item in job["items"]:
                for frame in item["frames"]:
                    self.assertTrue(os.path.isfile(frame["path"]))
                    self.assertEqual(
                        os.path.commonpath([host_real, os.path.realpath(frame["path"])]),
                        host_real,
                    )


if __name__ == "__main__":
    unittest.main()
