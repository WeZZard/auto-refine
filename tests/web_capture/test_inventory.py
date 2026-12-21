"""Window selector checks, default scenario setup, and control truncation in HTML capture."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.files import read_json, write_json, write_text
from tests.support.processes import run_web_capture


class WebCaptureInventoryTests(unittest.TestCase):
    def test_missing_window_selector_fails(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        html_path = write_text(
            os.path.join(tmp, "page.html"),
            "<!doctype html><title>INIT</title><div class='win'><button>Go</button></div>",
        )
        spec_path = write_json(
            os.path.join(tmp, "bad_sel.json"),
            {"html": html_path, "window_selector": ".missing-win", "scenarios": {"home": []}},
        )

        proc = run_web_capture("--spec", spec_path, "--out", os.path.join(tmp, "out"), "--mode", "static")
        self.assertNotEqual(proc.returncode, 0)

    def test_default_scenario_runs_setup(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        html_path = write_text(
            os.path.join(tmp, "page.html"),
            "<!doctype html><title>INIT</title><div class='win'><button>Go</button></div>",
        )
        spec_path = write_json(
            os.path.join(tmp, "default_spec.json"),
            {
                "html": html_path,
                "window_selector": ".win",
                "scenarios": {"default": ["document.title = 'DEFAULT_SETUP_EXECUTED'"]},
            },
        )
        out_dir = os.path.join(tmp, "out")

        proc = run_web_capture("--spec", spec_path, "--out", out_dir, "--mode", "inventory")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        inventory = read_json(os.path.join(out_dir, "inventory.json"))["scenarios"]["default"]
        self.assertEqual(inventory["title"], "DEFAULT_SETUP_EXECUTED")

    def test_truncated_controls_are_reported(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        many_buttons = "".join(f"<button>Btn{idx}</button>" for idx in range(210))
        html_path = write_text(
            os.path.join(tmp, "page.html"),
            f"<!doctype html><title>INIT</title><div class='win'>{many_buttons}</div>",
        )
        spec_path = write_json(
            os.path.join(tmp, "trunc_spec.json"),
            {"html": html_path, "window_selector": ".win"},
        )
        out_dir = os.path.join(tmp, "out")

        proc = run_web_capture("--spec", spec_path, "--out", out_dir, "--mode", "inventory")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        inventory = read_json(os.path.join(out_dir, "inventory.json"))["scenarios"]["default"]
        self.assertTrue(inventory.get("controls_truncated"))
        self.assertEqual(inventory.get("controls_total"), 210)
        self.assertEqual(len(inventory["controls"]), 200)
