"""Integration contract tests for final-frame freshness and localized stale-region detection (ffmpeg-backed)."""

from __future__ import annotations

import os
import unittest

from _autorefine.capture.integrity import check_input_events, check_stale_frame
from tests.support.files import make_temp_dir, read_json, read_text, write_json, write_jsonl
from tests.support.media import make_mp4, make_png, make_solid_mp4
from tests.support.paths import AUTOREFINE_DIR, SCRIPTS_DIR


class StaleFramesContractTests(unittest.TestCase):
    def test_localized_missing_region_is_stale(self) -> None:
        tmp = make_temp_dir(self)
        ref_white = make_png(os.path.join(tmp, "white.png"), color="white", size="200x200")
        localized_stale_mp4 = make_mp4(
            os.path.join(tmp, "stale.mp4"),
            "color=c=white:s=200x200:r=10:d=0.3,drawbox=x=160:y=0:w=40:h=40:color=black:t=fill",
        )
        res = check_stale_frame(video_path=localized_stale_mp4, reference_image_path=ref_white)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failure_reason"], "capture_stale")
        self.assertGreater(res["max_tile_l1"], res["max_block_l1"])

    def test_last_frame_is_used_not_first(self) -> None:
        wrapper_src = read_text(os.path.join(SCRIPTS_DIR, "verify_capture_integrity.py"))
        cli_src = read_text(os.path.join(AUTOREFINE_DIR, "cli", "verify_capture_integrity.py"))
        impl_src = read_text(os.path.join(AUTOREFINE_DIR, "capture", "integrity.py"))
        self.assertNotIn("eq(n,0)", wrapper_src)
        self.assertNotIn("eq(n,0)", cli_src)
        self.assertNotIn("eq(n,0)", impl_src)

        tmp = make_temp_dir(self)
        green_first = make_png(os.path.join(tmp, "green.png"), color="green", size="160x120")
        red_last = make_png(os.path.join(tmp, "red.png"), color="red", size="160x120")
        green_then_red_mp4 = make_mp4(
            os.path.join(tmp, "transition.mp4"),
            "color=c=green:s=160x120:r=10:d=0.5,drawbox=enable='gte(t,0.25)':x=0:y=0:w=160:h=120:color=red:t=fill",
        )

        vs_first = check_stale_frame(video_path=green_then_red_mp4, reference_image_path=green_first)
        self.assertFalse(vs_first["ok"])
        self.assertEqual(vs_first["failure_reason"], "capture_stale")

        vs_last = check_stale_frame(video_path=green_then_red_mp4, reference_image_path=red_last)
        self.assertTrue(vs_last["ok"])

    def test_manifest_requires_both_checks_and_honors_read_only_mode(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        case_dir = os.path.join(run_dir, "cases", "sc1")
        vid = make_solid_mp4(os.path.join(case_dir, "video.mp4"), color="green")
        settle = make_png(os.path.join(case_dir, "settle_check.png"), color="green")
        events = write_jsonl(
            os.path.join(case_dir, "input_events.jsonl"),
            [{"t": 10.1, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": "ok"}],
        )
        manifest_path = write_json(
            os.path.join(run_dir, "run_manifest.json"),
            {"session_id": "s", "run_index": 1, "cases": [{"case_id": "sc1", "exit_code": 0}]},
        )

        # Read-only checks do not touch run_manifest.json.
        self.assertTrue(
            check_input_events(events, run_dir=run_dir, case_id="sc1", update_manifest=False)["ok"]
        )
        self.assertTrue(
            check_stale_frame(vid, settle, run_dir=run_dir, case_id="sc1", update_manifest=False)["ok"]
        )
        self.assertNotIn("integrity_verified", read_json(manifest_path)["cases"][0])

        # Passing check_input_events alone keeps integrity_verified False while settle_check.png exists.
        self.assertTrue(check_input_events(events, run_dir=run_dir, case_id="sc1")["ok"])
        after_inputs = read_json(manifest_path)["cases"][0]
        self.assertTrue(after_inputs["inputs_check_passed"])
        self.assertFalse(after_inputs["integrity_verified"])

        # Passing check_stale_frame completes verification and sets integrity_verified True.
        self.assertTrue(check_stale_frame(vid, settle, run_dir=run_dir, case_id="sc1")["ok"])
        after_both = read_json(manifest_path)["cases"][0]
        self.assertTrue(after_both["stale_check_passed"])
        self.assertTrue(after_both["integrity_verified"])


if __name__ == "__main__":
    unittest.main()
