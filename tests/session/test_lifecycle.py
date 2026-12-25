"""Unit tests for session bootstrap rollback and active session pointer safety."""

from __future__ import annotations

import os
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, write_text


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_temp_dir(self)
        self.builder = SessionBuilder(self.tmp)

    def test_failed_bootstrap_keeps_active_session_pointer(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        good_html = write_text(os.path.join(repo_dir, "good.html"), "<p>Good</p>")

        good_boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "2",
            "--source-path", good_html, "--source-kind", "prototype",
            "--instruction", "Build.",
            task="good",
        )

        with self.assertRaises(SystemExit):
            self.builder.bootstrap(
                config_path,
                "--mode", "rounds", "--rounds", "2",
                "--source-path", os.path.join(repo_dir, "missing.html"),
                "--source-kind", "prototype",
                task="bad",
            )

        pointer = read_json(os.path.join(repo_dir, ".auto-refine", "active_session.json"))
        self.assertEqual(pointer["state_path"], good_boot["state_path"])

    def test_failed_bootstrap_after_allocation_removes_partial_session_dir(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        good_html = write_text(os.path.join(repo_dir, "good.html"), "<p>Good</p>")
        good_boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "2",
            "--source-path", good_html, "--source-kind", "prototype",
            "--instruction", "Build.",
            task="good",
        )

        bad_proto_dir = self.builder.path("bad_proto")
        os.makedirs(bad_proto_dir)
        secret_file = write_text(self.builder.path("outside_secret.js"), "SECRET")
        os.symlink(secret_file, os.path.join(bad_proto_dir, "leak.js"))
        bad_html = write_text(os.path.join(bad_proto_dir, "index.html"), '<script src="leak.js"></script>')

        runs_root = os.path.join(repo_dir, ".auto-refine", "runs")
        existing_sessions = set(os.listdir(runs_root))
        with self.assertRaises(ValueError):
            self.builder.bootstrap(
                config_path,
                "--mode", "rounds", "--rounds", "2",
                "--source-path", bad_html, "--source-kind", "prototype",
                "--instruction", "Build.",
                task="bad-lock",
            )

        self.assertEqual(set(os.listdir(runs_root)), existing_sessions)
        pointer = read_json(os.path.join(repo_dir, ".auto-refine", "active_session.json"))
        self.assertEqual(pointer["state_path"], good_boot["state_path"])

    def test_same_second_bootstrap_allocates_distinct_session_and_failed_second_preserves_first(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        source_a = write_text(os.path.join(repo_dir, "source_a.html"), "<p>Source A</p>")
        source_b = write_text(os.path.join(repo_dir, "source_b.html"), "<p>Source B</p>")
        frozen_now = "2026-12-24T12:00:00Z"

        first = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "2",
            "--source-path", source_a, "--source-kind", "prototype",
            "--instruction", "First session.",
            "--now", frozen_now,
            task="same-second",
        )
        first_dir = first["session_dir"]
        self.assertTrue(os.path.isdir(first_dir))

        # A second successful bootstrap in the same second must allocate its own distinct session directory.
        second = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "2",
            "--source-path", source_b, "--source-kind", "prototype",
            "--instruction", "Second session.",
            "--now", frozen_now,
            task="same-second",
        )
        self.assertNotEqual(first_dir, second["session_dir"])
        self.assertTrue(os.path.isfile(os.path.join(first_dir, "brief.json")))
        self.assertTrue(os.path.isfile(os.path.join(second["session_dir"], "brief.json")))

        # A failing bootstrap in the same second must never delete either previously created session directory.
        bad_proto_dir = self.builder.path("same_sec_bad_proto")
        os.makedirs(bad_proto_dir)
        outside = write_text(self.builder.path("same_sec_outside.js"), "SECRET")
        os.symlink(outside, os.path.join(bad_proto_dir, "leak.js"))
        bad_html = write_text(os.path.join(bad_proto_dir, "index.html"), '<script src="leak.js"></script>')

        with self.assertRaises(ValueError):
            self.builder.bootstrap(
                config_path,
                "--mode", "rounds", "--rounds", "2",
                "--source-path", bad_html, "--source-kind", "prototype",
                "--instruction", "Failing third session.",
                "--now", frozen_now,
                task="same-second",
            )

        self.assertTrue(os.path.isdir(first_dir))
        self.assertTrue(os.path.isfile(os.path.join(first_dir, "brief.json")))
        self.assertTrue(os.path.isfile(os.path.join(first_dir, "source", "lock_manifest.json")))
        self.assertTrue(os.path.isdir(second["session_dir"]))
        self.assertTrue(os.path.isfile(os.path.join(second["session_dir"], "brief.json")))

    def test_standalone_capture_init_session_uses_exclusive_dir_isolated_from_bootstrap_rollback(self) -> None:
        from _autorefine import primitives
        from unittest import mock

        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        runs_root = os.path.join(repo_dir, ".auto-refine", "runs")
        fixed_id = "demo-app-macos-20261224T120000Z"

        with (
            mock.patch.object(primitives, "format_session_id", return_value=fixed_id),
            mock.patch.object(primitives, "_format_session_id", return_value=fixed_id),
        ):
            reserved_id, reserved_dir = primitives.reserve_new_session_dir(runs_root, fixed_id)
            self.assertEqual(reserved_id, fixed_id)
            # Standalone capture init-session (no explicit session_dir/session_id) must reserve its own exclusive dir.
            cap_manifest = primitives.allocate_session_and_run(
                runs_root=runs_root,
                task="demo",
                product="app",
                platform="macos",
                tz_name="UTC",
            )
            self.assertNotEqual(
                os.path.abspath(cap_manifest["session_dir"]),
                os.path.abspath(reserved_dir),
                "Standalone capture init-session joined bootstrap's reserved session directory",
            )

    def test_bootstrap_blocks_external_join_until_commit_and_rollback_preserves_foreign_runs(self) -> None:
        from _autorefine import primitives
        from _autorefine.session import SourceLocker
        from unittest import mock

        config_path = self.builder.project()
        proto = write_text(self.builder.path("join_proto", "index.html"), "<p>Join</p>")
        observed = {"join_blocked": False, "session_dir": ""}

        def _join_and_fail(self_locker: SourceLocker, *args: object, **kwargs: object) -> dict[str, object]:
            sdir = self_locker.session_dir
            observed["session_dir"] = sdir
            try:
                primitives.allocate_session_and_run(
                    runs_root=os.path.dirname(sdir),
                    task="join-test",
                    product="TestApp",
                    platform="macOS",
                    tz_name="UTC",
                    session_dir=sdir,
                )
            except RuntimeError:
                observed["join_blocked"] = True
            # Also simulate an independent foreign run directory already present before rollback.
            foreign_run = os.path.join(sdir, "run-2")
            os.makedirs(foreign_run, exist_ok=True)
            write_text(os.path.join(foreign_run, "keep.txt"), "foreign-work")
            raise ValueError("simulated source lock failure")

        with mock.patch.object(SourceLocker, "lock_and_update_brief", autospec=True, side_effect=_join_and_fail):
            with self.assertRaises(ValueError):
                self.builder.bootstrap(
                    config_path,
                    "--mode", "rounds", "--rounds", "1",
                    "--source-path", proto, "--source-kind", "prototype",
                    "--instruction", "Build.",
                    task="join-test",
                )

        self.assertTrue(observed["join_blocked"], "External allocate_session_and_run joined an uncommitted bootstrapping session")
        self.assertTrue(
            os.path.isfile(os.path.join(observed["session_dir"], "run-2", "keep.txt")),
            "Bootstrap rollback deleted an independently created run-2 directory",
        )

    def test_bootstrap_reservation_serializes_admission_and_rollback_preserves_late_concurrent_run(self) -> None:
        import threading
        from _autorefine import primitives, session as session_mod
        from unittest import mock

        config_path = self.builder.project()
        proto = write_text(self.builder.path("race_proto", "index.html"), "<p>Race</p>")

        # 1. Explicit join immediately after reserve_new_session_dir returns must NOT bypass bootstrap admission.
        reserved_ready = threading.Event()
        join_started = threading.Event()
        allow_bootstrap_continue = threading.Event()
        holder: dict[str, object] = {"sdir": "", "join_blocked": False, "join_manifest": None}
        real_reserve = session_mod.reserve_new_session_dir

        def _paused_reserve(*args: object, **kwargs: object) -> tuple[str, str]:
            sid, sdir = real_reserve(*args, **kwargs)
            holder["sdir"] = sdir
            reserved_ready.set()
            join_started.wait(timeout=3.0)
            allow_bootstrap_continue.wait(timeout=3.0)
            return sid, sdir

        def _join_thread() -> None:
            reserved_ready.wait(timeout=3.0)
            join_started.set()
            try:
                holder["join_manifest"] = primitives.allocate_session_and_run(
                    runs_root=os.path.dirname(str(holder["sdir"])),
                    task="race-join",
                    product="TestApp",
                    platform="macOS",
                    tz_name="UTC",
                    session_dir=str(holder["sdir"]),
                )
            except RuntimeError:
                holder["join_blocked"] = True
            finally:
                allow_bootstrap_continue.set()

        t = threading.Thread(target=_join_thread, daemon=True)
        t.start()
        with mock.patch.object(session_mod, "reserve_new_session_dir", side_effect=_paused_reserve):
            self.builder.bootstrap(
                config_path,
                "--mode", "rounds", "--rounds", "1",
                "--source-path", proto, "--source-kind", "prototype",
                "--instruction", "Build.",
                task="race-join",
            )
        t.join(timeout=3.0)
        self.assertTrue(
            holder["join_blocked"],
            f"External join slipped past marker check right after reservation: {holder['join_manifest']}",
        )

        # 2. Even if an external run-2 appears right before rollback removes the session dir, rollback must NOT delete it.
        sdir_rb: dict[str, str] = {"path": ""}
        real_listdir = os.listdir
        real_rmtree = session_mod.shutil.rmtree
        injected = {"done": False}

        def _fail_lock(self_locker: session_mod.SourceLocker, *args: object, **kwargs: object) -> dict[str, object]:
            sdir_rb["path"] = self_locker.session_dir
            raise ValueError("fail lock to trigger rollback")

        def _inject_run2_before_rmtree(path: str, *args: object, **kwargs: object) -> None:
            if sdir_rb["path"] and os.path.abspath(path) == os.path.abspath(sdir_rb["path"]) and not injected["done"]:
                injected["done"] = True
                run2 = os.path.join(sdir_rb["path"], "run-2")
                os.makedirs(run2, exist_ok=True)
                write_text(os.path.join(run2, "run_manifest.json"), '{"run_index": 2}\n')
            real_rmtree(path, *args, **kwargs)

        def _inject_after_listdir(path: str) -> list[str]:
            entries = real_listdir(path)
            if sdir_rb["path"] and os.path.abspath(path) == os.path.abspath(sdir_rb["path"]) and not injected["done"]:
                injected["done"] = True
                run2 = os.path.join(sdir_rb["path"], "run-2")
                os.makedirs(run2, exist_ok=True)
                write_text(os.path.join(run2, "run_manifest.json"), '{"run_index": 2}\n')
            return entries

        with (
            mock.patch.object(session_mod.SourceLocker, "lock_and_update_brief", autospec=True, side_effect=_fail_lock),
            mock.patch.object(session_mod.os, "listdir", side_effect=_inject_after_listdir),
            mock.patch.object(session_mod.shutil, "rmtree", side_effect=_inject_run2_before_rmtree),
        ):
            with self.assertRaises(ValueError):
                self.builder.bootstrap(
                    config_path,
                    "--mode", "rounds", "--rounds", "1",
                    "--source-path", proto, "--source-kind", "prototype",
                    "--instruction", "Build.",
                    task="race-rollback",
                )
        if injected["done"]:
            self.assertTrue(
                os.path.isfile(os.path.join(sdir_rb["path"], "run-2", "run_manifest.json")),
                "Bootstrap rollback recursively deleted a late concurrent run-2 directory",
            )


if __name__ == "__main__":
    unittest.main()
