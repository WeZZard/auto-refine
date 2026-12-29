"""CLI contract tests for refine_controller.py exit codes, state initialization, and capability gates."""

from __future__ import annotations

import os
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, write_text
from tests.support.processes import run_cli, run_cli_json


class RefineControllerCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_temp_dir(self)
        self.builder = SessionBuilder(self.tmp)

    def test_init_config_uses_qa_ledger_defaults_and_honors_explicit_paths(self) -> None:
        config_path = self.builder.path(".auto-refine", "config.json")
        for options, expected in (
            ((), "qa-ledger.md"),
            (("--ledger-target", "iPad Pro"), "qa-ledger-ipad-pro.md"),
            (("--ledger-target", "iPad Pro", "--ledger-path", "docs/checks.md"), "docs/checks.md"),
        ):
            with self.subTest(options=options):
                config = run_cli_json(
                    "autorefine.py", "session", "init-config",
                    "--config", config_path, "--app-name", "Notes", "--platform", "ios",
                    "--principle", "Keep text legible.",
                    "--ui-test-command", "./test-ui", "--full-test-command", "./test-all",
                    *options,
                )
                self.assertEqual(config["ledger_path"], expected)
                self.assertEqual(read_json(config_path)["ledger_path"], expected)

    def test_check_exits_zero_on_continue_and_ten_on_wrap_up(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        boot = run_cli_json(
            "autorefine.py",
            "session",
            "bootstrap",
            "--config", config_path,
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "polish",
            "--mode", "rounds",
            "--rounds", "1",
        )
        session_dir = boot["session_dir"]

        continue_res = run_cli_json(
            "autorefine.py", "session",
            "check",
            "--session-dir", session_dir,
            "--for-wave",
            expect_rc=0,
        )
        self.assertEqual(continue_res["action"], "continue")

        run_cli_json(
            "autorefine.py", "session",
            "record-round",
            "--session-dir", session_dir,
            "--wave", "1",
            "--round-id", "round_one",
            "--status", "pass",
            "--duration-sec", "30",
        )
        wrap_res = run_cli_json(
            "autorefine.py", "session",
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
            "autorefine.py",
            "session",
            "bootstrap",
            "--config", config_path,
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "convert",
            "--mode", "rounds",
            "--rounds", "1",
            "--source-path", proto_html,
            "--source-kind", "prototype",
            "--instruction", "Build.",
        )
        session_dir = boot["session_dir"]
        run_cli_json(
            "autorefine.py", "session",
            "record-round",
            "--session-dir", session_dir,
            "--wave", "1",
            "--round-id", "round_one",
            "--status", "pass",
            "--duration-sec", "30",
        )
        write_text(os.path.join(session_dir, "exploration_map.json"), "{corrupted json")

        proc = run_cli("autorefine.py", "session", "check", "--session-dir", session_dir, "--for-wave")
        self.assertNotEqual(proc.returncode, 10)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.returncode, 2)

    def test_failed_capability_gate_in_brief_blocks_controller_check(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        boot = run_cli_json(
            "autorefine.py",
            "session",
            "bootstrap",
            "--config", config_path,
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "task",
            "--mode", "rounds",
            "--rounds", "2",
            "--target-version", "27",
        )
        session_dir = boot["session_dir"]

        run_cli_json(
            "autorefine.py",
            "session",
            "init-brief",
            "--session-dir", session_dir,
            "--destination-platform", "Android",
            "--destination-version", "16",
        )
        run_cli_json(
            "autorefine.py", "session",
            "check-capabilities",
            "--session-dir", session_dir,
            "--skip-live-doctor",
            expect_rc=2,
        )

        proc = run_cli("autorefine.py", "session", "check", "--session-dir", session_dir, "--for-wave")
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotEqual(proc.returncode, 10)
        self.assertEqual(proc.returncode, 2)

    def test_init_writes_state_gitignore_and_active_session_pointer(self) -> None:
        repo_dir = self.builder.path("manual_repo")
        session_dir = os.path.join(repo_dir, ".auto-refine", "runs", "manual_session")
        os.makedirs(session_dir)

        evaluation = run_cli_json(
            "autorefine.py",
            "session",
            "init-state",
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
            "autorefine.py",
            "session",
            "bootstrap",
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
            "--source-kind", "prototype",
            "--instruction", "Build a macOS app.",
            "--now", "2026-12-21T06:30:00Z",
        )
        check_res = run_cli_json(
            "autorefine.py", "session",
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
            "autorefine.py",
            "session",
            "init-state",
            "--session-dir", session_dir,
            "--mode", "until",
            "--until", "2026-12-21T13:00:00Z",
            "--tz", "UTC",
            "--buffer-minutes", "0",
            "--now", "2026-12-21T12:00:00Z",
        )
        proc = run_cli(
            "autorefine.py", "session",
            "extend",
            "--session-dir", session_dir,
            "--until", "2026-12-21T12:30:00Z",
            "--now", "2026-12-21T12:00:00Z",
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_active_session_resolution_rejects_concurrent_or_finalized_sessions(self) -> None:
        config_path = self.builder.project("ambient_repo")
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        runs_root = os.path.join(repo_dir, ".auto-refine", "runs")

        boot_mac = run_cli_json(
            "autorefine.py",
            "session",
            "bootstrap",
            "--config", config_path,
            "--runs-root", runs_root,
            "--task", "mac-polish",
            "--mode", "rounds",
            "--rounds", "1",
        )
        boot_ios = run_cli_json(
            "autorefine.py",
            "session",
            "bootstrap",
            "--config", config_path,
            "--runs-root", runs_root,
            "--task", "ios-polish",
            "--platform", "iOS",
            "--mode", "rounds",
            "--rounds", "1",
        )

        # Two unfinalized sessions make unqualified CWD resolution fail closed with exit 2.
        ambig = run_cli("autorefine.py", "session", "check", "--for-wave", cwd=repo_dir)
        self.assertEqual(ambig.returncode, 2, ambig.stderr)
        self.assertIn("Multiple unfinalized sessions", ambig.stderr)

        # Finalizing both sessions marks state.json finalized_at and blocks unqualified check.
        run_cli_json("autorefine.py", "session", "finalize", "--session-dir", boot_mac["session_dir"], "--no-serve")
        run_cli_json("autorefine.py", "session", "finalize", "--session-dir", boot_ios["session_dir"], "--no-serve")
        self.assertIn("finalized_at", read_json(boot_ios["state_path"]))

        closed = run_cli("autorefine.py", "session", "check", "--for-wave", cwd=repo_dir)
        self.assertEqual(closed.returncode, 2, closed.stderr)
        self.assertIn("already finalized", closed.stderr)

    def test_start_round_persists_active_rounds_minimally_and_with_edge_metadata(self) -> None:
        config_path = self.builder.project("start_round_repo")
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        boot = run_cli_json(
            "autorefine.py",
            "session",
            "bootstrap",
            "--config", config_path,
            "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
            "--task", "polish",
            "--mode", "rounds",
            "--rounds", "2",
            "--now", "2026-12-21T12:00:00Z",
        )
        session_dir = boot["session_dir"]
        state_path = boot["state_path"]

        minimal = run_cli_json(
            "autorefine.py", "session",
            "start-round",
            "--session-dir", session_dir,
            "--round-id", "round_minimal",
            "--now", "2026-12-21T12:01:00Z",
        )
        self.assertEqual(minimal["round_id"], "round_minimal")
        self.assertIsNone(minimal["wave"])
        self.assertNotIn("edge_id", minimal)
        self.assertNotIn("run_dir", minimal)

        with_meta = run_cli_json(
            "autorefine.py", "session",
            "start-round",
            "--session-dir", session_dir,
            "--round-id", "round_with_edge",
            "--wave", "2",
            "--edge-id", "e_launch",
            "--run-dir", "run-1",
            "--now", "2026-12-21T12:02:00Z",
        )
        self.assertEqual(with_meta["round_id"], "round_with_edge")
        self.assertEqual(with_meta["wave"], 2)
        self.assertEqual(with_meta["edge_id"], "e_launch")
        self.assertEqual(with_meta["run_dir"], "run-1")

        persisted = read_json(state_path)["active_rounds"]
        self.assertEqual(set(persisted.keys()), {"round_minimal", "round_with_edge"})
        self.assertEqual(persisted["round_minimal"]["started_at"], "2026-12-21T12:01:00+00:00")
        self.assertEqual(persisted["round_with_edge"]["edge_id"], "e_launch")
        self.assertEqual(persisted["round_with_edge"]["run_dir"], "run-1")


if __name__ == "__main__":
    unittest.main()
