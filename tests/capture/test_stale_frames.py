"""Unit tests for final-frame freshness and localized stale-region detection."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.capture.integrity import check_stale_frame
from tests.support.files import read_text
from tests.support.media import make_mp4, make_png
from tests.support.paths import AUTOREFINE_DIR, SCRIPTS_DIR


class StaleFramesTests(unittest.TestCase):
    def test_localized_missing_region_is_stale(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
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

        tmp = self.enterContext(tempfile.TemporaryDirectory())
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
