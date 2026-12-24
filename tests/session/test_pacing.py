"""Unit tests for session pacing, corrupt ledger fail-closed checks, and deadline extension."""

from __future__ import annotations

import datetime as dt
import os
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
    start_round_state,
)
from _autorefine.session.controller import SessionController

from tests.support.builders import SessionBuilder, controller_args
from tests.support.files import make_temp_dir, read_json, write_json, write_text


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
        self.tmp = make_temp_dir(self)
        self.builder = SessionBuilder(self.tmp)

    def test_corrupt_ledger_blocks_wrap_up(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        proto_html = write_text(os.path.join(repo_dir, "proto.html"), "<p>Proto</p>")
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_html, "--source-kind", "prototype",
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
                "--source-kind", "prototype",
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
                "--source-kind", "prototype",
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

    def test_record_round_rejects_unregistered_exploration_edge_and_audits_mode_change(self) -> None:
        cfg_path = self.builder.project("map_sync_repo")
        boot = self.builder.bootstrap(
            cfg_path,
            "--mode", "rounds",
            "--rounds", "2",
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
                    "--edge-id", "missing_edge",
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

    def test_spring_forward_dst_deadline_and_cutoff_use_real_utc_seconds(self) -> None:
        session_dir = self.builder.path("dst_spring_zero_buf")
        state_path = _init_state_file(
            session_dir,
            "--mode", "until",
            "--until", "2026-03-08T03:01:00-07:00",
            "--tz", "America/Los_Angeles",
            "--buffer-minutes", "0",
            "--default-round-sec", "180",
            "--now", "2026-03-08T01:59:00-08:00",
        )
        ev = evaluate_state(
            read_json(state_path),
            "2026-03-08T01:59:00-08:00",
            for_wave=True,
            session_dir=session_dir,
        )
        self.assertEqual(ev["seconds_to_cutoff"], 120.0)
        self.assertEqual(ev["action"], "wrap_up")
        self.assertEqual(ev["reason"], "insufficient_time_for_one_round")

        buf_dir = self.builder.path("dst_spring_buffered")
        buf_state_path = _init_state_file(
            buf_dir,
            "--mode", "until",
            "--until", "2026-03-08T03:01:00-07:00",
            "--tz", "America/Los_Angeles",
            "--buffer-minutes", "20",
            "--default-round-sec", "180",
            "--now", "2026-03-08T01:30:00-08:00",
        )
        buf_state = read_json(buf_state_path)
        self.assertEqual(buf_state["cutoff"], "2026-03-08T01:41:00-08:00")
        buf_ev = evaluate_state(
            buf_state,
            "2026-03-08T01:40:00-08:00",
            for_wave=True,
            session_dir=buf_dir,
        )
        self.assertEqual(buf_ev["seconds_to_cutoff"], 60.0)
        self.assertEqual(buf_ev["action"], "wrap_up")

    def test_fall_back_dst_cutoff_and_elapsed_round_duration_use_real_utc_seconds(self) -> None:
        session_dir = self.builder.path("dst_fall_back")
        state_path = _init_state_file(
            session_dir,
            "--mode", "until",
            "--until", "2026-11-01T01:10:00-08:00",
            "--tz", "America/Los_Angeles",
            "--buffer-minutes", "20",
            "--default-round-sec", "180",
            "--now", "2026-11-01T01:30:00-07:00",
        )
        state = read_json(state_path)
        self.assertEqual(state["cutoff"], "2026-11-01T01:50:00-07:00")
        ev = evaluate_state(
            state,
            "2026-11-01T01:48:00-07:00",
            for_wave=True,
            session_dir=session_dir,
        )
        self.assertEqual(ev["seconds_to_cutoff"], 120.0)
        self.assertEqual(ev["action"], "wrap_up")

        spring_dir = self.builder.path("dst_spring_elapsed")
        spring_state_path = _init_state_file(
            spring_dir,
            "--mode", "rounds",
            "--rounds", "2",
            "--tz", "America/Los_Angeles",
            "--now", "2026-03-08T01:58:00-08:00",
        )
        start_round_state(
            spring_state_path,
            controller_args(
                "start-round",
                "--session-dir", spring_dir,
                "--round-id", "dst_round",
                "--now", "2026-03-08T01:59:00-08:00",
            ),
        )
        record_round_state(
            spring_state_path,
            controller_args(
                "record-round",
                "--session-dir", spring_dir,
                "--wave", "1",
                "--round-id", "dst_round",
                "--status", "pass",
                "--now", "2026-03-08T03:01:00-07:00",
            ),
        )
        recorded = read_json(spring_state_path)["rounds"][0]
        self.assertEqual(recorded["duration_sec"], 120.0)

    def test_start_round_records_minimal_and_edge_bound_entries_in_process(self) -> None:
        session_dir = self.builder.path("in_process_start_round")
        state_path = _init_state_file(
            session_dir,
            "--mode", "rounds",
            "--rounds", "2",
            "--tz", "UTC",
            "--now", "2026-12-21T12:00:00Z",
        )
        controller = SessionController(state_path)
        minimal = controller.start_round(
            controller_args(
                "start-round",
                "--session-dir", session_dir,
                "--round-id", "round_minimal",
                "--now", "2026-12-21T12:01:00Z",
            )
        )
        self.assertEqual(minimal["round_id"], "round_minimal")
        self.assertNotIn("edge_id", minimal)
        self.assertNotIn("run_dir", minimal)

        edge_bound = controller.start_round(
            controller_args(
                "start-round",
                "--session-dir", session_dir,
                "--round-id", "round_edge",
                "--wave", "1",
                "--edge-id", "e0",
                "--run-dir", "run-1",
                "--now", "2026-12-21T12:02:00Z",
            )
        )
        self.assertEqual(edge_bound["edge_id"], "e0")
        self.assertEqual(edge_bound["run_dir"], "run-1")
        persisted = read_json(state_path)["active_rounds"]
        self.assertEqual(set(persisted.keys()), {"round_minimal", "round_edge"})
        self.assertEqual(persisted["round_edge"]["edge_id"], "e0")
        self.assertEqual(persisted["round_edge"]["run_dir"], "run-1")

    def test_record_round_falls_back_to_active_edge_when_identifier_is_falsy_non_string(self) -> None:
        session_dir = self.builder.path("falsy_edge_id_fallback")
        self.builder.exploration_map(os.path.join(session_dir, "exploration_map.json"))
        state_path = _init_state_file(
            session_dir,
            "--mode", "rounds",
            "--rounds", "2",
            "--tz", "UTC",
            "--now", "2026-12-21T12:00:00Z",
        )
        start_round_state(
            state_path,
            controller_args(
                "start-round",
                "--session-dir", session_dir,
                "--round-id", "r_falsy",
                "--wave", "1",
                "--edge-id", "e0",
                "--run-dir", "run-1",
                "--now", "2026-12-21T12:01:00Z",
            ),
        )
        args = controller_args(
            "record-round",
            "--session-dir", session_dir,
            "--round-id", "r_falsy",
            "--wave", "1",
            "--status", "pass",
            "--now", "2026-12-21T12:02:00Z",
        )
        args.edge_id = 0
        args.run_dir = 0
        rc, _ = record_round_state(state_path, args)
        self.assertEqual(rc, 0)
        recorded = read_json(state_path)["rounds"][0]
        self.assertEqual(recorded["edge_id"], "e0")
        self.assertEqual(recorded["run_dir"], "run-1")


if __name__ == "__main__":
    unittest.main()
