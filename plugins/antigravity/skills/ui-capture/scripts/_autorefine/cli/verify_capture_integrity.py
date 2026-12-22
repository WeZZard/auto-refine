"""Command-line interface for capture freshness (`check-stale`) and input-event (`check-inputs`) verification."""

from __future__ import annotations

import argparse
import json

from _autorefine.capture.integrity import (
    EXIT_CAPTURE_STALE,
    EXIT_INPUT_UNAVAILABLE,
    check_input_events,
    check_stale_frame,
)


def cmd_check_stale(args: argparse.Namespace) -> int:
    res = check_stale_frame(
        video_path=args.video,
        reference_image_path=args.reference_image,
        max_mean_l1=args.max_mean_l1,
        max_block_l1=args.max_block_l1,
        run_dir=args.run_dir,
        case_id=args.case_id,
        update_manifest=not args.no_update_manifest,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else EXIT_CAPTURE_STALE


def cmd_check_inputs(args: argparse.Namespace) -> int:
    res = check_input_events(
        input_events_path=args.input_events,
        probe_jsonl_path=args.probe_jsonl,
        tolerance_sec=args.tolerance_sec,
        run_dir=args.run_dir,
        case_id=args.case_id,
        allow_static=args.allow_static,
        update_manifest=not args.no_update_manifest,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else EXIT_INPUT_UNAVAILABLE


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify capture frame freshness and input-event delivery.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_st = sub.add_parser(
        "check-stale",
        help="Fail with exit 19 (capture_stale) when video final frame diverges from settle screenshot.",
    )
    p_st.add_argument("--video", required=True)
    p_st.add_argument("--reference-image", required=True)
    p_st.add_argument("--max-mean-l1", type=float, default=12.0)
    p_st.add_argument("--max-block-l1", type=float, default=28.0)
    p_st.add_argument("--run-dir", default=None)
    p_st.add_argument("--case-id", default=None)
    p_st.add_argument(
        "--no-update-manifest",
        action="store_true",
        help="Run a pure read-only freshness check without mutating run_manifest.json.",
    )
    p_st.set_defaults(func=cmd_check_stale)

    p_in = sub.add_parser(
        "check-inputs",
        help="Fail with exit 18 (hardware_input_unavailable) when test inputs break the contract.",
    )
    p_in.add_argument("--input-events", required=True)
    p_in.add_argument("--probe-jsonl", default=None)
    p_in.add_argument("--tolerance-sec", type=float, default=1.0)
    p_in.add_argument("--run-dir", default=None)
    p_in.add_argument("--case-id", default=None)
    p_in.add_argument(
        "--allow-static",
        action="store_true",
        help="Allow static-only inspection cases with zero test input events.",
    )
    p_in.add_argument(
        "--no-update-manifest",
        action="store_true",
        help="Run a pure read-only input-event check without mutating run_manifest.json.",
    )
    p_in.set_defaults(func=cmd_check_inputs)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)
