"""External CLI characterization tests for workspace staging, work queues, and audit rebasing."""

from __future__ import annotations

import os
import tarfile
import tempfile
import unittest

from tests.support.files import read_json, read_text, write_json, write_text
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
        frame_rel = os.path.join("cases", "open_sheet", "slices", "win_01", "frame_00000.png")
        frame_abs = os.path.join(run_dir, frame_rel)
        os.makedirs(os.path.dirname(frame_abs), exist_ok=True)
        write_text(frame_abs, "stub")

        plan_path = os.path.join(run_dir, "audit_plan.json")
        write_json(
            plan_path,
            {
                "schema_version": 2,
                "run_dir": "/remote/vm/run-1",
                "jobs": [
                    {
                        "job_id": "job_01",
                        "case_id": "open_sheet",
                        "window_id": "win_01",
                        "frames": [
                            {
                                "frame_index": 0,
                                "path": "/remote/vm/run-1/" + frame_rel,
                                "rel_path": frame_rel,
                            }
                        ],
                    }
                ],
            },
        )

        rebased = run_cli_json("prepare_audit_jobs.py", "--rebase-only", "--run-dir", run_dir)
        self.assertEqual(os.path.realpath(rebased["run_dir"]), os.path.realpath(run_dir))
        saved = read_json(plan_path)
        self.assertEqual(
            os.path.realpath(saved["jobs"][0]["frames"][0]["path"]),
            os.path.realpath(frame_abs),
        )


if __name__ == "__main__":
    unittest.main()
