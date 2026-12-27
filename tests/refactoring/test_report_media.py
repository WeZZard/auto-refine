"""Exercise motion comparisons with real, short FFmpeg clips."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from _autorefine.report import MediaPackager
from tests.support.files import make_temp_dir
from tests.support.media import make_solid_mp4


class ReportMediaTests(unittest.TestCase):
    def test_motion_comparison_probes_each_packaged_clip_once_per_build(self) -> None:
        tmp = make_temp_dir(self)
        packager = MediaPackager(tmp, tmp, os.path.join(tmp, "report"))
        before = os.path.join(tmp, "left.mp4")
        after = make_solid_mp4(os.path.join(tmp, "right.mp4"), "green", size="120x240", seconds=0.5)
        defect = {
            "defect_id": "d1", "category": "motion", "before": {"video": before}, "after": {"video": after},
        }

        # Rebuild at the same paths, reversing which clip needs its last frame held.
        for width, height, seconds, left_width in ((160, 120, 0.2, 320), (240, 240, 0.8, 240)):
            with self.subTest(seconds=seconds):
                make_solid_mp4(before, "red", size=f"{width}x{height}", seconds=seconds)
                with mock.patch.object(
                    MediaPackager, "probe_video_stream", wraps=MediaPackager.probe_video_stream
                ) as probe:
                    result = packager.package_defect(defect, "e1")

                self.assertEqual(result["before"]["video_size"], [width, height])
                self.assertEqual(result["after"]["video_size"], [120, 240])
                total = left_width + 8 + 120
                self.assertEqual(result["compare_video_size"], [total, 240])
                self.assertEqual(result["compare_video_layout"], {
                    "before_x": 0.0, "before_w": round(left_width / total, 5),
                    "after_x": round((left_width + 8) / total, 5), "after_w": round(120 / total, 5),
                })
                comparison = os.path.join(packager.out_dir, result["compare_video_rel"])
                duration = MediaPackager.probe_video_stream(comparison)["duration"]
                self.assertAlmostEqual(duration, max(seconds, 0.5), delta=1 / 30)
                for side in ("before", "after"):
                    clip = os.path.join(packager.out_dir, result[side]["video_rel"])
                    self.assertEqual(probe.call_args_list.count(mock.call(clip)), 1, clip)
