"""CLI contract tests for refine_controller.py exit codes, state initialization, and capability gates."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, write_text
from tests.support.processes import run_cli, run_cli_json


class RefineControllerCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)

    def test_check_exits_zero_on_continue_and_ten_on_wrap_up(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        boot = run_cli_json(
            "refine_controller.py",
            "bootstrap-session",
            "--config", config_path,
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "polish",
            "--mode", "rounds",
            "--rounds", "1",
        )
        session_dir = boot["session_dir"]

        continue_res = run_cli_json(
            "refine_controller.py",
            "check",
            "--session-dir", session_dir,
            "--for-wave",
            expect_rc=0,
        )
        self.assertEqual(continue_res["action"], "continue")

        run_cli_json(
            "refine_controller.py",
            "record-round",
            "--session-dir", session_dir,
            "--wave", "1",
            "--round-id", "round_one",
            "--status", "pass",
            "--duration-sec", "30",
        )
        wrap_res = run_cli_json(
            "refine_controller.py",
            "check",
            "--session-dir", session_dir,
            "--for-wave",
            expect_rc=10,
        )
        self.assertEqual(wrap_res["action"], "wrap_up")

    def test_check_exits_two_when_behavior_ledger_is_corrupted(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        proto_html = write_text(os.path.join(repo_dir, "proto.html"), "<p>Proto</p>")
        boot = run_cli_json(
            "refine_controller.py",
            "bootstrap-session",
            "--config", config_path,
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "convert",
            "--mode", "rounds",
            "--rounds", "1",
            "--source-path", proto_html,
            "--source-kind", "html_wireframe",
            "--instruction", "Build.",
        )
        session_dir = boot["session_dir"]
        run_cli_json(
            "refine_controller.py",
            "record-round",
            "--session-dir", session_dir,
            "--wave", "1",
            "--round-id", "round_one",
            "--status", "pass",
            "--duration-sec", "30",
        )
        write_text(os.path.join(session_dir, "behaviors.json"), "{corrupted json")

        proc = run_cli("refine_controller.py", "check", "--session-dir", session_dir, "--for-wave")
        self.assertNotEqual(proc.returncode, 10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.returncode, 2)

    def test_failed_capability_gate_in_brief_blocks_controller_check(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        boot = run_cli_json(
            "refine_controller.py",
            "bootstrap-session",
            "--config", config_path,
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "task",
            "--mode", "rounds",
            "--rounds", "2",
            "--target-version", "27",
            "--ui-technology", "AppKit",
        )
        session_dir = boot["session_dir"]

        run_cli_json(
            "session_brief.py",
            "init",
            "--session-dir", session_dir,
            "--target-platform", "Android",
            "--target-version", "16",
        )
        run_cli_json(
            "session_brief.py",
            "check-capabilities",
            "--session-dir", session_dir,
            "--skip-live-doctor",
            expect_rc=12,
        )

        proc = run_cli("refine_controller.py", "check", "--session-dir", session_dir, "--for-wave")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotEqual(proc.returncode, 10)
        self.assertEqual(proc.returncode, 2)

    def test_init_writes_state_gitignore_and_active_session_pointer(self) -> None:
        repo_dir = self.builder.path("manual_repo")
        session_dir = os.path.join(repo_dir, ".auto-refine", "runs", "manual_session")
        os.makedirs(session_dir)

        evaluation = run_cli_json(
            "refine_controller.py",
            "init",
            "--session-dir", session_dir,
            "--mode", "until",
            "--until", "2026-12-21T13:00:00Z",
            "--tz", "UTC",
            "--buffer-minutes", "0",
            "--now", "2026-12-21T12:00:00Z",
        )
        self.assertEqual(evaluation["action"], "continue")
        state_path = os.path.join(session_dir, "state.json")
        self.assertTrue(os.path.isfile(state_path))
        self.assertTrue(os.path.isfile(os.path.join(repo_dir, ".auto-refine", ".gitignore")))
        pointer = read_json(os.path.join(repo_dir, ".auto-refine", "active_session.json"))
        self.assertEqual(pointer["state_path"], os.path.abspath(state_path))

    def test_pending_config_bootstrap_freezes_deadline_and_check_exits_ten_past_deadline(self) -> None:
        repo_dir = self.builder.path("scratch_repo")
        proto_html = write_text(os.path.join(repo_dir, "wireframe.html"), "<p>Wireframe</p>")
        boot = run_cli_json(
            "refine_controller.py",
            "bootstrap-session",
            "--allow-pending-config",
            "--config", os.path.join(repo_dir, ".auto-refine", "config.json"),
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "build-app",
            "--product", "NewApp",
            "--platform", "macOS 27",
            "--mode", "until",
            "--until", "07:00",
            "--tz", "UTC",
            "--buffer-minutes", "10",
            "--source-path", proto_html,
            "--source-kind", "html_wireframe",
            "--instruction", "Build a macOS app.",
            "--now", "2026-12-21T06:30:00Z",
        )
        check_res = run_cli_json(
            "refine_controller.py",
            "check",
            "--session-dir", boot["session_dir"],
            "--for-wave",
            "--now", "2026-12-21T07:01:00Z",
            expect_rc=10,
        )
        self.assertEqual(check_res["action"], "wrap_up")

    def test_extend_rejects_earlier_deadline_with_nonzero_exit(self) -> None:
        session_dir = self.builder.path("session")
        os.makedirs(session_dir)
        run_cli_json(
            "refine_controller.py",
            "init",
            "--session-dir", session_dir,
            "--mode", "until",
            "--until", "2026-12-21T13:00:00Z",
            "--tz", "UTC",
            "--buffer-minutes", "0",
            "--now", "2026-12-21T12:00:00Z",
        )
        proc = run_cli(
            "refine_controller.py",
            "extend",
            "--session-dir", session_dir,
            "--until", "2026-12-21T12:30:00Z",
            "--now", "2026-12-21T12:00:00Z",
        )
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
