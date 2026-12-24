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


if __name__ == "__main__":
    unittest.main()
