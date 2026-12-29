"""End-to-end input-event separation and stale video frame verification workflow."""

from __future__ import annotations

import os
import unittest

from tests.support.files import make_temp_dir, write_jsonl
from tests.support.media import make_png, make_solid_mp4
from tests.support.processes import run_cli_json


class CaptureIntegrityWorkflowTests(unittest.TestCase):
    def test_setup_inputs_are_separated_and_stale_video_is_detected(self) -> None:
        tmp = make_temp_dir(self)
        green_png = make_png(os.path.join(tmp, "green.png"), color="green")
        green_mp4 = make_solid_mp4(os.path.join(tmp, "green.mp4"), color="green")
        red_png = make_png(os.path.join(tmp, "red.png"), color="red")

        probe_file = write_jsonl(
            os.path.join(tmp, "probe.jsonl"),
            [
                {"type": "probe_init", "bundle_id": "example.Notes", "process": "Notes", "media_time": 100.0},
                {"type": "window_start", "window_id": 1, "media_time": 105.0, "reason": "mouse"},
                {"type": "window_end", "window_id": 1, "start_media_time": 105.0, "end_media_time": 105.4, "reasons": ["mouse"]},
            ],
        )
        events_file = write_jsonl(
            os.path.join(tmp, "input_events.jsonl"),
            [
                {"t": 101.0, "phase": "setup", "class": "pointer", "path": "accessibility", "target": "bring_to_front", "result": "ok"},
                {"t": 105.1, "phase": "test", "class": "pointer", "path": "hardware", "target": "click(320,240)", "result": "ok"},
                {"t": 106.0, "phase": "test", "class": "typing_text", "path": "accessibility", "target": "Search field", "result": "ok"},
            ],
        )

        valid_inputs = run_cli_json(
            "autorefine.py", "capture", "check-inputs",
            "--input-events", events_file, "--probe-jsonl", probe_file, "--app-bundle-id", "example.Notes",
        )
        self.assertTrue(valid_inputs["ok"])

        bad_events = write_jsonl(
            os.path.join(tmp, "bad_events.jsonl"),
            [{"t": 105.1, "phase": "test", "class": "pointer", "path": "accessibility", "target": "AXPress button", "result": "ok"}],
        )
        rejected_inputs = run_cli_json(
            "autorefine.py", "capture", "check-inputs",
            "--input-events", bad_events, "--probe-jsonl", probe_file, "--app-bundle-id", "example.Notes",
            expect_rc=18,
        )
        self.assertFalse(rejected_inputs["ok"])

        fresh_video = run_cli_json(
            "autorefine.py", "capture", "check-stale",
            "--video", green_mp4, "--reference-image", green_png,
            expect_rc=0,
        )
        self.assertTrue(fresh_video["ok"])

        stale_video = run_cli_json(
            "autorefine.py", "capture", "check-stale",
            "--video", green_mp4, "--reference-image", red_png,
            expect_rc=19,
        )
        self.assertFalse(stale_video["ok"])
