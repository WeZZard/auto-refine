"""Animation timeline stepping and output directory cleanup in HTML interaction capture."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.files import read_json, read_text, write_json, write_text
from tests.support.processes import run_web_capture


def _write_fade_fixture(root: str) -> tuple[str, str, str]:
    long_html = write_text(
        os.path.join(root, "long.html"),
        "<!doctype html><style>#box{opacity:1;transition:opacity 4200ms linear;}#box.off{opacity:0;}</style>"
        "<button id='btn' onclick=\"document.getElementById('box').classList.add('off')\">Go</button><div id='box'>Hi</div>",
    )
    instant_html = write_text(
        os.path.join(root, "inst.html"),
        "<!doctype html><button id='btn' onclick=\"document.getElementById('box').style.display='none'\">Go</button><div id='box'>Hi</div>",
    )
    spec_path = write_json(
        os.path.join(root, "spec.json"),
        {
            "html": long_html,
            "viewport": {"width": 320, "height": 200},
            "cases": [{"id": "fade_case", "scenario": None, "inputs": [{"id": "go", "click": "#btn", "fps": 10}]}],
        },
    )
    return spec_path, long_html, instant_html


class WebCaptureInteractionTests(unittest.TestCase):
    def test_long_transition_is_captured_to_end(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        spec_path, _, _ = _write_fade_fixture(tmp)
        out_dir = os.path.join(tmp, "out")

        proc = run_web_capture("--spec", spec_path, "--out", out_dir, "--mode", "interaction")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        long_motion = read_json(os.path.join(out_dir, "fade_case", "go", "motion.json"))
        self.assertGreaterEqual(max(long_motion["steps_ms"]), 4200, "4200 ms transition must step all the way to 4200 ms")

    def test_recapture_removes_stale_frames(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        spec_path, _, instant_html = _write_fade_fixture(tmp)
        out_dir = os.path.join(tmp, "out")

        first_proc = run_web_capture("--spec", spec_path, "--out", out_dir, "--mode", "interaction")
        self.assertEqual(first_proc.returncode, 0, first_proc.stderr)

        second_proc = run_web_capture("--spec", spec_path, "--html", instant_html, "--out", out_dir, "--mode", "interaction")
        self.assertEqual(second_proc.returncode, 0, second_proc.stderr)

        case_out = os.path.join(out_dir, "fade_case", "go")
        pngs_on_disk = sorted(fn for fn in os.listdir(case_out) if fn.endswith(".png"))
        instant_motion = read_json(os.path.join(case_out, "motion.json"))
        self.assertEqual(sorted(instant_motion["frames"]), pngs_on_disk, "Re-capture must purge stale PNG frames from prior runs")

        event_lines = [line for line in read_text(os.path.join(case_out, "input_events.jsonl")).splitlines() if line.strip()]
        self.assertEqual(len(event_lines), 1, "Re-capture must not append duplicate lines onto old input_events.jsonl")
