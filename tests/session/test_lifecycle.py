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

    def test_standalone_capture_defaults_to_an_interaction_test(self) -> None:
        from _autorefine.primitives import allocate_session_and_run

        manifest = allocate_session_and_run(self.builder.path("runs"))
        self.assertEqual(manifest["task"], "interaction-test")
        self.assertTrue(manifest["session_id"].startswith("interaction-test-"))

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

    def test_failed_bootstrap_cleans_up_partial_session_directory(self) -> None:
        from _autorefine.session import SourceLocker
        from unittest import mock

        config_path = self.builder.project()
        proto = write_text(self.builder.path("fail_proto", "index.html"), "<p>Fail</p>")
        observed = {"session_dir": ""}

        def _fail_lock(self_locker: SourceLocker, *args: object, **kwargs: object) -> dict[str, object]:
            observed["session_dir"] = self_locker.session_dir
            raise ValueError("simulated source lock failure")

        with mock.patch.object(SourceLocker, "lock_and_update_brief", autospec=True, side_effect=_fail_lock):
            with self.assertRaises(ValueError):
                self.builder.bootstrap(
                    config_path,
                    "--mode", "rounds", "--rounds", "1",
                    "--source-path", proto, "--source-kind", "prototype",
                    "--instruction", "Build.",
                    task="fail-cleanup",
                )

        self.assertTrue(observed["session_dir"])
        self.assertFalse(os.path.exists(observed["session_dir"]), "Failed bootstrap left partial session directory behind")


if __name__ == "__main__":
    unittest.main()
