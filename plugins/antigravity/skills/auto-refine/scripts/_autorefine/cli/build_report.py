"""Command-line interface for building 100% offline Before/After HTML and Markdown comparison reports."""

from __future__ import annotations

import argparse
import json

from _autorefine.report import build_report


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build 100% offline Before/After comparison HTML and Markdown report."
    )
    parser.add_argument("--session-dir", required=True, help="Session directory containing exploration_map.json.")
    parser.add_argument("--map", default=None, help="Optional override path to exploration_map.json.")
    parser.add_argument("--out-dir", default=None, help="Output report directory (default: <session_dir>/report).")
    parser.add_argument(
        "--latest-pointer",
        default=None,
        help="Optional HTML redirect path (e.g. .auto-refine/latest-report.html).",
    )
    parser.add_argument(
        "--no-video-stitch",
        action="store_true",
        help="Copy videos as-is without ffmpeg trimming or side-by-side stitching.",
    )
    parser.add_argument(
        "--include-raw-instructions",
        action="store_true",
        help="Opt in to rendering verbatim user conversation quotes inside report HTML/Markdown.",
    )
    args = parser.parse_args()

    result = build_report(
        session_dir=args.session_dir,
        map_path=args.map,
        out_dir=args.out_dir,
        latest_pointer=args.latest_pointer,
        stitch_videos=not args.no_video_stitch,
        include_raw_instructions=args.include_raw_instructions,
    )
    print(json.dumps(result, indent=2))
    return 0
