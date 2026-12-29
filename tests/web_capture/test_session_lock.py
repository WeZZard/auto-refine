"""Session source-lock enforcement in HTML web capture."""

from __future__ import annotations

import os
from pathlib import Path
import unittest

from _autorefine.session import lock_source_artifact

from tests.support.files import make_temp_dir, write_json, write_text
from tests.support.processes import run_web_capture


class WebCaptureSessionLockTests(unittest.TestCase):
    def test_live_browser_resolves_the_locked_entry_and_alternate_pages(self) -> None:
        tmp = make_temp_dir(self)
        source = os.path.join(tmp, "prototype")
        write_text(os.path.join(source, "index.html"), "<h1>Start</h1>")
        write_text(os.path.join(source, "long name.html"), "<h1>Alternate</h1>")
        session = os.path.join(tmp, "session")
        lock = lock_source_artifact(session, source)
        args = ("--print-locked-url", "--session-dir", session)

        entry = run_web_capture(*args)
        self.assertEqual(entry.returncode, 0, entry.stderr)
        self.assertEqual(entry.stdout.strip(), Path(lock["entry_path"]).resolve().as_uri())
        alternate = run_web_capture(*args, "--html", "long name.html", cwd=lock["locked_path"])
        self.assertEqual(alternate.returncode, 0, alternate.stderr)
        self.assertEqual(alternate.stdout.strip(), Path(lock["locked_path"], "long name.html").resolve().as_uri())

    def test_live_browser_requires_a_current_lock(self) -> None:
        tmp = make_temp_dir(self)
        source = write_text(os.path.join(tmp, "index.html"), "<h1>Start</h1>")
        session = os.path.join(tmp, "session")
        lock = lock_source_artifact(session, source)
        args = ("--print-locked-url", "--session-dir", session)
        for options in (("--html", source), ("--html", "https://example.com"), ("--html",), ("--out", tmp)):
            with self.subTest(options=options):
                rejected = run_web_capture(*args, *options)
                self.assertNotEqual(rejected.returncode, 0)
                self.assertEqual(rejected.stdout, "")
        missing = run_web_capture("--print-locked-url", "--html", source)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("--session-dir", missing.stderr)

        write_json(os.path.join(session, "source", "lock_manifest.json"), {**lock, "invalidated": True})
        invalidated = run_web_capture(*args)
        self.assertNotEqual(invalidated.returncode, 0)
        self.assertIn("source lock is invalid", invalidated.stderr)

    def test_capture_rejects_unlocked_html(self) -> None:
        tmp = make_temp_dir(self)
        locked_html = write_text(os.path.join(tmp, "proto", "index.html"), "<h1>Locked</h1>\n")
        session_dir = os.path.join(tmp, "session")
        lock_source_artifact(session_dir, locked_html, kind="prototype")

        outside_html = write_text(os.path.join(tmp, "outside.html"), "<h1>Unlocked</h1>\n")
        spec_path = write_json(
            os.path.join(tmp, "spec.json"),
            {"html": outside_html, "scenarios": {"home_view": []}},
        )
        out_dir = os.path.join(tmp, "out")

        proc = run_web_capture("--session-dir", session_dir, "--spec", spec_path, "--out", out_dir, "--mode", "static")
        self.assertNotEqual(proc.returncode, 0, "html_capture.mjs --session-dir must reject unlocked HTML paths")
        self.assertIn("outside locked session snapshot", proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(out_dir, "home_view.png")))
