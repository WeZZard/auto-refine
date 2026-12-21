"""Command-line interface for hybrid native-FPS frame extraction and timeline analysis."""

from __future__ import annotations

import argparse
import json
import os

from _autorefine.capture.queue_runner import ensure_queued
from _autorefine.capture.timeline_analysis import extract_and_analyze_video


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract passthrough PNGs and build a hybrid VFR/CFR sorted-PTS frame map."
    )
    parser.add_argument("video", help="Path to recorded video file (e.g. video.mp4).")
    parser.add_argument("out_dir", help="Output frames directory (writes raw/ and frame_map.json).")
    parser.add_argument("--test-log", default=None, help="Optional UI test log file for event mapping.")
    parser.add_argument("--min-hold", type=float, default=0.35, help="Minimum hold plateau duration (sec).")
    parser.add_argument(
        "--skip-pixel-diff",
        action="store_true",
        help="Skip downscaled RGB pixel-diff pass (use PTS intervals only).",
    )
    parser.add_argument(
        "--log-regex",
        default=r"^\s*t\s*=\s*([0-9]+(?:\.[0-9]+)?)s\s+(.*)",
        help="Regex with group(1)=seconds and group(2)=message.",
    )
    parser.add_argument(
        "--log-align",
        choices=["tail", "head"],
        default="tail",
        help="Align UI log timestamps against final frame (tail) or first frame (head).",
    )
    args = parser.parse_args()
    ensure_queued(label=f"extract_frames {os.path.basename(args.video)}")

    summary = extract_and_analyze_video(
        args.video,
        args.out_dir,
        test_log=args.test_log,
        min_hold=args.min_hold,
        skip_pixel_diff=args.skip_pixel_diff,
        log_regex=args.log_regex,
        log_align=args.log_align,
    )
    print(json.dumps(summary, indent=2))
    return 0
