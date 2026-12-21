"""Path-traversal and slug validation in HTML web capture."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.files import write_json, write_text
from tests.support.processes import run_web_capture


class WebCapturePathSafetyTests(unittest.TestCase):
    def test_traversal_scenario_id_is_rejected(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        clean_html = write_text(os.path.join(tmp, "clean.html"), "<h1>Clean</h1>\n")
        bad_spec = write_json(
            os.path.join(tmp, "bad_spec.json"),
            {"html": clean_html, "scenarios": {"../escape": []}},
        )
        out_dir = os.path.join(tmp, "out")

        proc = run_web_capture("--spec", bad_spec, "--out", out_dir, "--mode", "static")
        self.assertNotEqual(proc.returncode, 0, "Path traversal scenario ID must fail closed")
        self.assertFalse(os.path.exists(os.path.join(tmp, "escape.png")))
