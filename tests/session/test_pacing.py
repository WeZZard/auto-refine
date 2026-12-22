"""Unit tests for session pacing, corrupt ledger fail-closed checks, and deadline extension."""

from __future__ import annotations

import datetime as dt
import os
import tempfile
import unittest

from _autorefine.session import (
    SessionIntegrityError,
    bootstrap_session_state,
    build_initial_state,
    clear_pending_config_for_sessions,
    evaluate_state,
    extend_session_state,
    init_config_payload,
    record_round_state,
)

from tests.support.builders import SessionBuilder, controller_args
from tests.support.files import read_json, write_json, write_text


def _init_state_file(session_dir: str, *argv: str) -> str:
    os.makedirs(session_dir, exist_ok=True)
    state_path = os.path.join(session_dir, "state.json")
    state, _ = build_initial_state(
        controller_args("init", "--session-dir", session_dir, *argv),
        state_path,
    )
    return write_json(state_path, state)


class SessionPacingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)

    def test_corrupt_ledger_blocks_wrap_up(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        proto_html = write_text(os.path.join(repo_dir, "proto.html"), "<p>Proto</p>")
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_html, "--source-kind", "html_wireframe",
            "--instruction", "Build.",
        )
        session_dir = boot["session_dir"]
        state_path = boot["state_path"]

        record_round_state(
            state_path,
            controller_args(
                "record-round",
                "--session-dir", session_dir,
                "--wave", "1",
                "--round-id", "round_one",
                "--status", "pass",
                "--duration-sec", "30",
            ),
        )
        write_text(os.path.join(session_dir, "behaviors.json"), "{corrupted json")

        with self.assertRaises(SessionIntegrityError):
            evaluate_state(
                read_json(state_path),
                None,
                for_wave=True,
                session_dir=session_dir,
            )

    def test_deadline_is_frozen_before_config_exists(self) -> None:
        repo_dir = self.builder.path("scratch_repo")
        proto_html = write_text(os.path.join(repo_dir, "wireframe.html"), "<p>Wireframe</p>")

        boot = bootstrap_session_state(
            controller_args(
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
        )
        self.assertTrue(boot["config_pending"])

        evaluation = evaluate_state(
            read_json(boot["state_path"]),
            "2026-12-21T07:01:00Z",
            for_wave=True,
            session_dir=boot["session_dir"],
        )
        self.assertEqual(evaluation["action"], "wrap_up")
        self.assertEqual(evaluation["deadline"], "2026-12-21T07:00:00+00:00")

    def test_extend_keeps_zero_buffer(self) -> None:
        session_dir = self.builder.path("zero_buffer")
        state_path = _init_state_file(
            session_dir,
            "--mode", "until",
            "--until", "2026-12-21T13:00:00Z",
            "--tz", "UTC",
            "--buffer-minutes", "0",
            "--now", "2026-12-21T12:00:00Z",
        )

        result = extend_session_state(
            state_path,
            controller_args(
                "extend",
                "--session-dir", session_dir,
                "--hours", "0.1",
                "--now", "2026-12-21T12:00:00Z",
            ),
        )
        self.assertEqual(result["cutoff"], "2026-12-21T13:06:00+00:00")
        self.assertEqual(result["deadline"], "2026-12-21T13:06:00+00:00")

    def test_extend_rejects_earlier_deadline(self) -> None:
        session_dir = self.builder.path("reject_shrink")
        state_path = _init_state_file(
            session_dir,
            "--mode", "until",
            "--until", "2026-12-21T13:00:00Z",
            "--tz", "UTC",
            "--buffer-minutes", "0",
            "--now", "2026-12-21T12:00:00Z",
        )

        with self.assertRaises(SystemExit):
            extend_session_state(
                state_path,
                controller_args(
                    "extend",
                    "--session-dir", session_dir,
                    "--until", "2026-12-21T12:30:00Z",
                    "--now", "2026-12-21T12:00:00Z",
                ),
            )

    def test_add_rounds_counts_passed_rounds(self) -> None:
        session_dir = self.builder.path("add_rounds")
        state_path = _init_state_file(
            session_dir,
            "--mode", "until",
            "--until", "2026-12-21T13:00:00Z",
            "--tz", "UTC",
            "--buffer-minutes", "0",
            "--now", "2026-12-21T12:00:00Z",
        )
        for round_id in ("round_one", "round_two", "round_three"):
            record_round_state(
                state_path,
                controller_args(
                    "record-round",
                    "--session-dir", session_dir,
                    "--wave", "1",
                    "--round-id", round_id,
                    "--status", "pass",
                    "--duration-sec", "30",
                    "--now", "2026-12-21T12:05:00Z",
                ),
            )

        result = extend_session_state(
            state_path,
            controller_args(
                "extend",
                "--session-dir", session_dir,
                "--add-rounds", "2",
                "--now", "2026-12-21T12:10:00Z",
            ),
        )
        self.assertEqual(result["target_rounds"], 5)
        self.assertEqual(result["mode"], "hybrid")

    def test_extend_hours_across_dst_uses_utc(self) -> None:
        session_dir = self.builder.path("dst")
        state_path = _init_state_file(
            session_dir,
            "--mode", "until",
            "--until", "2026-03-08T01:30:00-08:00",
            "--tz", "America/Los_Angeles",
            "--buffer-minutes", "0",
            "--now", "2026-03-08T01:00:00-08:00",
        )

        result = extend_session_state(
            state_path,
            controller_args(
                "extend",
                "--session-dir", session_dir,
                "--hours", "2",
                "--now", "2026-03-08T01:00:00-08:00",
            ),
        )
        before_utc = dt.datetime.fromisoformat("2026-03-08T01:30:00-08:00").astimezone(dt.timezone.utc)
        after_utc = dt.datetime.fromisoformat(result["deadline"]).astimezone(dt.timezone.utc)
        self.assertEqual((after_utc - before_utc).total_seconds(), 7200.0)

    def test_pending_config_blocks_round_recording_until_cleared(self) -> None:
        repo_dir = self.builder.path("pending_guard_repo")
        cfg_path = os.path.join(repo_dir, ".auto-refine", "config.json")
        proto_html = write_text(os.path.join(repo_dir, "wireframe.html"), "<p>Wireframe</p>")
        boot = bootstrap_session_state(
            controller_args(
                "bootstrap-session",
                "--allow-pending-config",
                "--config", cfg_path,
                "--runs-root", os.path.join(repo_dir, ".auto-refine", "runs"),
                "--task", "build-app",
                "--product", "NewApp",
                "--platform", "macOS 27",
                "--mode", "rounds",
                "--rounds", "2",
                "--source-path", proto_html,
                "--source-kind", "html_wireframe",
                "--instruction", "Build a macOS app.",
            )
        )
        with self.assertRaisesRegex(SessionIntegrityError, "still pending"):
            record_round_state(
                boot["state_path"],
                controller_args(
                    "record-round",
                    "--session-dir", boot["session_dir"],
                    "--wave", "1",
                    "--round-id", "r1",
                    "--status", "pass",
                    "--duration-sec", "20",
                ),
            )

        write_json(
            cfg_path,
            init_config_payload(
                app_name="NewApp",
                platform="macOS 27",
                target_devices="",
                hig_standard="",
                principles=["Keep UI crisp."],
                auditor_model=None,
                auditor_reasoning_effort=None,
                record_command=None,
                ui_test_command="true",
                full_test_command="true",
                static_check_command=None,
                deploy_command=None,
                ledger_path=None,
                ledger_target=None,
            ),
        )
        cleared = clear_pending_config_for_sessions(cfg_path)
        self.assertEqual(cleared, [boot["state_path"]])
        self.assertFalse(read_json(boot["state_path"])["config_pending"])

        rc, _ = record_round_state(
            boot["state_path"],
            controller_args(
                "record-round",
                "--session-dir", boot["session_dir"],
                "--wave", "1",
                "--round-id", "r1",
                "--status", "pass",
                "--duration-sec", "20",
            ),
        )
        self.assertEqual(rc, 0)

    def test_record_round_rejects_unregistered_exploration_path_and_audits_mode_change(self) -> None:
        cfg_path = self.builder.project("map_sync_repo")
        boot = self.builder.bootstrap(
            cfg_path,
            "--mode", "rounds",
            "--rounds", "2",
            "--root-screen", "home",
            "--now", "2026-12-21T12:00:00Z",
        )
        with self.assertRaisesRegex(SessionIntegrityError, "not registered"):
            record_round_state(
                boot["state_path"],
                controller_args(
                    "record-round",
                    "--session-dir", boot["session_dir"],
                    "--wave", "1",
                    "--round-id", "r1",
                    "--path-id", "missing_path",
                    "--status", "pass",
                    "--duration-sec", "30",
                ),
            )
        self.assertEqual(read_json(boot["state_path"])["rounds"], [])

        ext = extend_session_state(
            boot["state_path"],
            controller_args(
                "extend",
                "--session-dir", boot["session_dir"],
                "--hours", "1",
                "--now", "2026-12-21T12:00:00Z",
            ),
        )
        self.assertEqual(ext["previous_mode"], "rounds")
        self.assertEqual(ext["mode"], "hybrid")
        self.assertTrue(ext["mode_changed"])
        self.assertEqual(len(read_json(boot["state_path"])["mode_transitions"]), 1)

        explicit_until = extend_session_state(
            boot["state_path"],
            controller_args(
                "extend",
                "--session-dir", boot["session_dir"],
                "--mode", "until",
                "--now", "2026-12-21T12:05:00Z",
            ),
        )
        self.assertEqual(explicit_until["previous_mode"], "hybrid")
        self.assertEqual(explicit_until["mode"], "until")
        self.assertIsNone(explicit_until["target_rounds"])


if __name__ == "__main__":
    unittest.main()
