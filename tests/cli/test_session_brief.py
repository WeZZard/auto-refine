"""CLI contract tests for session_brief.py brief merging, capability exit codes, source locking, and baselines."""

from __future__ import annotations

import os
import subprocess
import unittest

from tests.support.files import make_temp_dir, read_json, read_text, write_text
from tests.support.processes import run_cli, run_cli_json


class SessionBriefCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_temp_dir(self)

    def _path(self, *parts: str) -> str:
        return os.path.join(self.tmp, *parts)

    def test_check_capabilities_exits_two_and_persists_failed_gate_for_unsupported_target(self) -> None:
        session_dir = self._path("unsupported_session")
        run_cli_json(
            "autorefine.py",
            "session",
            "init-brief",
            "--session-dir", session_dir,
            "--self-reference",
            "--destination-platform", "Android",
            "--destination-version", "16",
        )
        result = run_cli_json(
            "autorefine.py", "session",
            "check-capabilities",
            "--session-dir", session_dir,
            "--skip-live-doctor",
            expect_rc=2,
        )
        self.assertFalse(result["ready"])
        brief = read_json(os.path.join(session_dir, "brief.json"))
        self.assertFalse(brief["capabilities"]["ready"])

    def test_check_capabilities_honors_workspace_dir_for_missing_from_scratch_project(self) -> None:
        session_dir = self._path("scratch_session")
        proto_html = write_text(self._path("prototype.html"), "<p>Proto</p>")
        future_project = self._path("not_created_yet", "MyMacApp")
        run_cli_json(
            "autorefine.py",
            "session",
            "init-brief",
            "--session-dir", session_dir,
            "--source-kind", "prototype",
            "--source-path", proto_html,
            "--instruction", "Build a macOS app from scratch.",
            "--destination-name", "MyMacApp",
            "--destination-target", "MyMacApp",
            "--destination-platform", "macOS",
            "--destination-version", "27",
            "--project-path", future_project,
        )
        proc = run_cli(
            "autorefine.py", "session",
            "check-capabilities",
            "--session-dir", session_dir,
            "--workspace-dir", self.tmp,
            "--skip-live-doctor",
        )
        self.assertNotIn("FileNotFoundError", proc.stderr)
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")

    def test_lock_source_updates_brief_and_manifest(self) -> None:
        proto_dir = self._path("proto")
        write_text(os.path.join(proto_dir, "styles.css"), "body { margin: 0; }")
        html_file = write_text(
            os.path.join(proto_dir, "index.html"),
            '<link rel="stylesheet" href="styles.css?v=9"><p>Proto</p>',
        )
        session_dir = self._path("session")
        run_cli_json(
            "autorefine.py",
            "session",
            "init-brief",
            "--session-dir", session_dir,
            "--source-kind", "prototype",
            "--source-path", html_file,
            "--destination-platform", "macOS",
        )
        lock_meta = run_cli_json(
            "autorefine.py", "session",
            "lock-source",
            "--session-dir", session_dir,
        )
        brief = read_json(os.path.join(session_dir, "brief.json"))
        self.assertEqual(brief["source"]["locked_path"], lock_meta["locked_path"])
        self.assertEqual(brief["source"]["sha256"], lock_meta["sha256"])
        manifest = read_json(os.path.join(session_dir, "manifest.json"))
        self.assertEqual(manifest["artifacts"]["source_lock"], "source/lock_manifest.json")

    def test_lock_source_hashes_dirty_git_reference_product_by_content(self) -> None:
        source_app = self._path("RefApp.app")
        os.makedirs(source_app)
        plist_path = write_text(os.path.join(source_app, "Info.plist"), "v1")
        subprocess.run(["git", "init", "-q"], cwd=source_app, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=source_app, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=source_app, check=True)
        subprocess.run(["git", "add", "."], cwd=source_app, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=source_app, check=True)

        first_lock = run_cli_json(
            "autorefine.py", "session",
            "lock-source",
            "--session-dir", self._path("session_one"),
            "--source-path", source_app,
            "--kind", "product",
        )
        self.assertNotEqual(first_lock["locked_path"], os.path.abspath(source_app))

        write_text(plist_path, "v2-uncommitted")
        self.assertEqual(read_text(os.path.join(first_lock["locked_path"], "Info.plist")), "v1")

        second_lock = run_cli_json(
            "autorefine.py", "session",
            "lock-source",
            "--session-dir", self._path("session_two"),
            "--source-path", source_app,
            "--kind", "product",
        )
        self.assertNotEqual(first_lock["sha256"], second_lock["sha256"])

    def test_save_guideline_attaches_entry_to_brief_and_version_change_clears_it(self) -> None:
        guidelines_root = self._path("guidelines")
        session_dir = self._path("session")
        run_cli_json(
            "autorefine.py",
            "session",
            "init-brief",
            "--session-dir", session_dir,
            "--self-reference",
            "--destination-platform", "macOS",
            "--destination-version", "26",
        )
        entry = run_cli_json(
            "autorefine.py", "session",
            "save-guideline",
            "--guidelines-root", guidelines_root,
            "--session-dir", session_dir,
            "--platform", "macOS",
            "--version", "26",
            "--title", "Materials",
            "--slug", "materials",
            "--url", "https://developer.apple.com/design/human-interface-guidelines/materials",
            "--content", "Materials guidance for macOS 26",
        )
        brief_path = os.path.join(session_dir, "brief.json")
        self.assertEqual(len(read_json(brief_path)["guidelines"]), 1)
        self.assertEqual(read_json(brief_path)["guidelines"][0]["sha256"], entry["sha256"])

        run_cli_json(
            "autorefine.py",
            "session",
            "init-brief",
            "--session-dir", session_dir,
            "--destination-version", "27",
        )
        self.assertEqual(read_json(brief_path)["guidelines"], [])

    def test_save_guideline_exits_two_when_guideline_mismatches_brief_target(self) -> None:
        guidelines_root = self._path("guidelines")
        session_dir = self._path("session")
        run_cli_json(
            "autorefine.py",
            "session",
            "init-brief",
            "--session-dir", session_dir,
            "--self-reference",
            "--destination-platform", "macOS",
            "--destination-version", "27",
        )
        proc = run_cli(
            "autorefine.py", "session",
            "save-guideline",
            "--guidelines-root", guidelines_root,
            "--session-dir", session_dir,
            "--platform", "iOS",
            "--version", "27",
            "--title", "Materials",
            "--url", "https://developer.apple.com/design/human-interface-guidelines/materials",
            "--content", "iOS guidance",
        )
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
