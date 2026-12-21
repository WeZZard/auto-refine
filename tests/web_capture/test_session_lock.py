"""Session source-lock enforcement in HTML web capture."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.session import lock_source_artifact

from tests.support.files import write_json, write_text
from tests.support.processes import run_web_capture


class WebCaptureSessionLockTests(unittest.TestCase):
    def test_capture_rejects_unlocked_html(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        locked_html = write_text(os.path.join(tmp, "proto", "index.html"), "<h1>Locked</h1>\n")
        session_dir = os.path.join(tmp, "session")
        lock_source_artifact(session_dir, locked_html, kind="html_wireframe")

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
