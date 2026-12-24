"""External CLI characterization tests for workspace staging, work queues, and audit rebasing."""

from __future__ import annotations

import os
import tarfile
import tempfile
import unittest

from _autorefine.capture.slicer import prepare_audit_jobs
from tests.support.files import read_json, read_text, write_json, write_text
from tests.support.media import make_mp4
from tests.support.processes import run_cli, run_cli_json


class CaptureSubsystemContractTests(unittest.TestCase):
    def test_stage_workspace_pack_unpack_roundtrip_and_traversal_guard(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        src = os.path.join(tmp, "repo")
        os.makedirs(os.path.join(src, "Sources"), exist_ok=True)
        write_text(os.path.join(src, "Sources", "App.swift"), "struct App {}\n")

        archive = os.path.join(tmp, "stage.tar.gz")
        packed = run_cli_json("stage_workspace.py", "pack", "--repo", src, "--out", archive)
        self.assertTrue(os.path.isfile(archive))
        self.assertEqual(packed["archive_path"], os.path.abspath(archive))
        self.assertGreaterEqual(packed["file_count"], 1)

        dest = os.path.join(tmp, "unpacked")
        unpacked = run_cli_json("stage_workspace.py", "unpack", "--archive", archive, "--dest", dest)
        self.assertEqual(unpacked["extracted_count"], packed["file_count"])
        self.assertEqual(read_text(os.path.join(dest, "Sources", "App.swift")), "struct App {}\n")

        # Escaping symlink fails closed during pack
        os.symlink("/etc/hosts", os.path.join(src, "unsafe_link"))
        esc_proc = run_cli("stage_workspace.py", "pack", "--repo", src, "--out", os.path.join(tmp, "esc.tar.gz"))
        self.assertNotEqual(esc_proc.returncode, 0)
        self.assertIn("Symlink escapes root boundary", esc_proc.stderr + esc_proc.stdout)

        bad_tar = os.path.join(tmp, "bad.tar.gz")
        with tarfile.open(bad_tar, "w:gz") as tf:
            payload = os.path.join(tmp, "p.txt")
            write_text(payload, "evil")
            tf.add(payload, arcname="../escape.txt")
        proc = run_cli("stage_workspace.py", "unpack", "--archive", bad_tar, "--dest", os.path.join(tmp, "bad_dest"))
        self.assertNotEqual(proc.returncode, 0)

    def test_work_queue_host_id_run_and_status(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        qroot = os.path.join(tmp, "queues")
        old_root = os.environ.get("AUTO_REFINE_QUEUE_ROOT")
        os.environ["AUTO_REFINE_QUEUE_ROOT"] = qroot
        try:
            host = run_cli_json("work_queue.py", "host-id")
            self.assertTrue(host["host_id"])
            self.assertTrue(host["platform"])

            proc = run_cli("work_queue.py", "run", "--label", "echo check", "--", "python3", "-c", "print('hello_q')")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("hello_q", proc.stdout)

            fail_proc = run_cli("work_queue.py", "run", "--label", "fail check", "--", "python3", "-c", "import sys; sys.exit(7)")
            self.assertEqual(fail_proc.returncode, 7)

            st = run_cli_json("work_queue.py", "status")
            self.assertIn("queues", st)
            self.assertEqual(st["queues"][0]["queue"], "test")
            self.assertGreaterEqual(len(st["queues"][0]["items"]), 2)
        finally:
            if old_root is None:
                os.environ.pop("AUTO_REFINE_QUEUE_ROOT", None)
            else:
                os.environ["AUTO_REFINE_QUEUE_ROOT"] = old_root

    def test_prepare_audit_jobs_rebase_only_rewrites_frame_paths(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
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

        rebased = run_cli_json("prepare_audit_jobs.py", "--rebase-only", "--run-dir", run_dir)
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
        tmp = self.enterContext(tempfile.TemporaryDirectory())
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


if __name__ == "__main__":
    unittest.main()
