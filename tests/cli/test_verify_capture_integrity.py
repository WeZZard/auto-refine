"""CLI contract tests for verify_capture_integrity.py exit codes."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.files import write_jsonl
from tests.support.media import make_png, make_solid_mp4
from tests.support.processes import run_cli_json


class VerifyCaptureIntegrityCliTests(unittest.TestCase):
    def test_check_inputs_with_accessibility_press_in_test_phase_exits_18(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        probe_file = write_jsonl(
            os.path.join(tmp, "probe.jsonl"),
            [
                {"type": "probe_init", "media_time": 100.0},
                {"type": "window_start", "window_id": 1, "media_time": 105.0, "reason": "mouse"},
                {
                    "type": "window_end",
                    "window_id": 1,
                    "start_media_time": 105.0,
                    "end_media_time": 105.4,
                    "reasons": ["mouse"],
                },
            ],
        )
        bad_events = write_jsonl(
            os.path.join(tmp, "bad_events.jsonl"),
            [
                {
                    "t": 105.1,
                    "phase": "test",
                    "class": "pointer",
                    "path": "accessibility",
                    "target": "AXPress button",
                    "result": "ok",
                }
            ],
        )
        payload = run_cli_json(
            "verify_capture_integrity.py",
            "check-inputs",
            "--input-events", bad_events,
            "--probe-jsonl", probe_file,
            expect_rc=18,
        )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["failure_reason"], "hardware_input_unavailable")

    def test_check_stale_on_stale_video_exits_19(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        green_mp4 = make_solid_mp4(os.path.join(tmp, "green.mp4"), color="green")
        red_png = make_png(os.path.join(tmp, "red.png"), color="red")
        payload = run_cli_json(
            "verify_capture_integrity.py",
            "check-stale",
            "--video", green_mp4,
            "--reference-image", red_png,
            expect_rc=19,
        )
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["failure_reason"], "capture_stale")

    def test_check_stale_on_fresh_video_exits_0(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        green_mp4 = make_solid_mp4(os.path.join(tmp, "green.mp4"), color="green")
        green_png = make_png(os.path.join(tmp, "green.png"), color="green")
        payload = run_cli_json(
            "verify_capture_integrity.py",
            "check-stale",
            "--video", green_mp4,
            "--reference-image", green_png,
            expect_rc=0,
        )
        self.assertTrue(payload["ok"])
