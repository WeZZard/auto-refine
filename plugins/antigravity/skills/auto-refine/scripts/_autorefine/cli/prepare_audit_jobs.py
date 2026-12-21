"""Command-line interface for deterministic on-disk single-app frame slicing and audit job packing."""

from __future__ import annotations

import argparse
import json
import os
import sys

from _autorefine.capture.queue_runner import ensure_queued
from _autorefine.capture.single_app_scheduler import rebase_audit_plan
from _autorefine.capture.single_app_slicer import prepare_audit_jobs


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read a run-N directory, map probe intervals onto a 0-based fixed-FPS grid, and emit audit_plan.json."
    )
    parser.add_argument("--run-dir", required=True, help="Path to `.auto-refine/runs/<session_id>/run-<N>`.")
    parser.add_argument(
        "--rebase-only",
        action="store_true",
        default=False,
        help="Rewrite guest absolute paths in an existing audit_plan.json onto --run-dir without ffmpeg or queueing.",
    )
    parser.add_argument("--target-frames-per-job", type=int, default=80)
    parser.add_argument("--max-cases-per-job", type=int, default=10)
    parser.add_argument("--heavy-window-frames", type=int, default=40)
    parser.add_argument(
        "--hard-max-frames-per-window",
        type=int,
        default=120,
        help="Max frames per continuity segment before overlapping split (default: 120; pass 60 for tighter fan-out).",
    )
    parser.add_argument("--overlap-frames", type=int, default=2)
    parser.add_argument(
        "--min-update-window-sec",
        type=float,
        default=0.02,
        help="Minimum duration (sec) for update-only micro-windows without explicit signals (default: 0.02).",
    )
    parser.add_argument(
        "--no-filter-micro-update-windows",
        dest="filter_micro_update_windows",
        action="store_false",
        default=True,
        help="Disable filtering of 1-tick update-only micro-windows shorter than --min-update-window-sec.",
    )
    parser.add_argument(
        "--dedup-static-holds",
        action="store_true",
        default=False,
        help="Collapse contiguous runs of >= 3 identical coded_index frames inside continuity windows to entry/exit boundaries.",
    )
    args = parser.parse_args()
    if args.rebase_only:
        try:
            summary = rebase_audit_plan(args.run_dir)
        except (OSError, ValueError) as exc:
            print(f"[prepare_audit_jobs] rebase error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(summary, indent=2))
        return 0

    ensure_queued(label=f"prepare_audit_jobs {os.path.basename(os.path.normpath(args.run_dir))}")

    summary = prepare_audit_jobs(
        run_dir=args.run_dir,
        target_frames_per_job=args.target_frames_per_job,
        max_cases_per_job=args.max_cases_per_job,
        heavy_window_frames=args.heavy_window_frames,
        hard_max_frames_per_window=args.hard_max_frames_per_window,
        overlap_frames=args.overlap_frames,
        min_update_window_sec=args.min_update_window_sec,
        filter_micro_update_windows=args.filter_micro_update_windows,
        dedup_static_holds=args.dedup_static_holds,
    )
    print(json.dumps(summary, indent=2))
    return 0
