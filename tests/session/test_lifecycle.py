"""Unit tests for session bootstrap rollback and active session pointer safety."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, write_text


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)

    def test_failed_bootstrap_keeps_active_session_pointer(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        good_html = write_text(os.path.join(repo_dir, "good.html"), "<p>Good</p>")

        good_boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "2",
            "--source-path", good_html, "--source-kind", "html_wireframe",
            "--instruction", "Build.",
            task="good",
        )

        with self.assertRaises(SystemExit):
            self.builder.bootstrap(
                config_path,
                "--mode", "rounds", "--rounds", "2",
                "--source-path", os.path.join(repo_dir, "missing.html"),
                "--source-kind", "html_wireframe",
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
            "--source-path", good_html, "--source-kind", "html_wireframe",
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
                "--source-path", bad_html, "--source-kind", "html_wireframe",
                "--instruction", "Build.",
                task="bad-lock",
            )

        self.assertEqual(set(os.listdir(runs_root)), existing_sessions)
        pointer = read_json(os.path.join(repo_dir, ".auto-refine", "active_session.json"))
        self.assertEqual(pointer["state_path"], good_boot["state_path"])


if __name__ == "__main__":
    unittest.main()
