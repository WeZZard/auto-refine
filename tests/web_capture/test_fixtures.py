"""Live HTML capture against committed slide and instant-cut panel fixtures."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.files import read_json, sha256_file
from tests.support.paths import FIXTURES_HTML_DIR
from tests.support.processes import run_web_capture


class WebCaptureFixtureTests(unittest.TestCase):
    def test_slide_fixture_shows_progressive_motion(self) -> None:
        spec_path = os.path.join(FIXTURES_HTML_DIR, "fixture_spec.json")
        slide_path = os.path.join(FIXTURES_HTML_DIR, "slide_panel.html")
        self.assertTrue(os.path.isfile(spec_path))
        self.assertTrue(os.path.isfile(slide_path))

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        slide_out = os.path.join(tmp, "slide")
        proc = run_web_capture("--spec", spec_path, "--out", slide_out, "--mode", "interaction")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        slide_dir = os.path.join(slide_out, "panel_open", "open_click")
        slide_open = read_json(os.path.join(slide_dir, "motion.json"))
        self.assertGreaterEqual(len(slide_open["animations"]), 1)
        self.assertGreaterEqual(slide_open["max_end_time_ms"], 250)
        self.assertGreaterEqual(len(slide_open["frames"]), 8)
        self.assertNotEqual(
            sha256_file(os.path.join(slide_dir, "t_0000ms.png")),
            sha256_file(os.path.join(slide_dir, "settled.png")),
            "Animated slide fixture must produce progressive visual motion between t=0ms and settled",
        )

    def test_instant_fixture_settles_at_zero(self) -> None:
        spec_path = os.path.join(FIXTURES_HTML_DIR, "fixture_spec.json")
        instant_path = os.path.join(FIXTURES_HTML_DIR, "instant_panel.html")
        self.assertTrue(os.path.isfile(spec_path))
        self.assertTrue(os.path.isfile(instant_path))

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        instant_out = os.path.join(tmp, "instant")
        proc = run_web_capture("--spec", spec_path, "--html", instant_path, "--out", instant_out, "--mode", "interaction")
        self.assertEqual(proc.returncode, 0, proc.stderr)

        instant_dir = os.path.join(instant_out, "panel_open", "open_click")
        instant_open = read_json(os.path.join(instant_dir, "motion.json"))
        self.assertEqual(len(instant_open["animations"]), 0)
        self.assertEqual(instant_open["max_end_time_ms"], 0)
        self.assertEqual(
            sha256_file(os.path.join(instant_dir, "t_0000ms.png")),
            sha256_file(os.path.join(instant_dir, "settled.png")),
            "Instant-cut fixture must settle immediately at t=0ms with zero transition motion",
        )
