"""Command-line interface for isolated blind observation + two-judge paired comparison job preparation and reconciliation."""

from __future__ import annotations

import argparse
import json
import os
import sys

from _autorefine.audit import (
    EXIT_RECAPTURE_REQUIRED,
    EXIT_REJUDGE_ONCE,
    prepare_pair_jobs,
    reconcile_two_judges,
)


def cmd_prepare(args: argparse.Namespace) -> int:
    res = prepare_pair_jobs(
        session_dir=args.session_dir,
        source_captures_dir=args.source_captures,
        app_run_dir=args.app_run_dir,
        app_captures_dir=args.app_captures,
        out_dir=args.out_dir,
        include_implemented=args.include_implemented,
        read_tool_name=args.read_tool,
    )
    print(json.dumps(res, indent=2))
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    if args.session_dir and args.behaviors:
        beh_dir = os.path.dirname(os.path.abspath(args.behaviors))
        if os.path.realpath(beh_dir) != os.path.realpath(args.session_dir):
            raise ValueError(
                f"--behaviors '{args.behaviors}' does not belong to --session-dir '{args.session_dir}'."
            )
    session_dir = args.session_dir or (os.path.dirname(os.path.abspath(args.behaviors)) if args.behaviors else ".")
    behaviors_path = args.behaviors or os.path.join(session_dir, "behaviors.json")
    default_map = os.path.join(session_dir, "exploration_map.json")
    map_path = args.map if args.map is not None else (default_map if os.path.isfile(default_map) else None)
    res = reconcile_two_judges(
        behaviors_path=behaviors_path,
        behavior_id=args.behavior_id,
        judge1_verdict=args.judge1_verdict,
        judge2_verdict=args.judge2_verdict,
        judge1_note=args.judge1_note,
        judge2_note=args.judge2_note,
        judge1_json=args.judge1_json,
        judge2_json=args.judge2_json,
        tiebreaker_verdict=args.tiebreaker_verdict,
        tiebreaker_note=args.tiebreaker_note,
        tiebreaker_json=args.tiebreaker_json,
        evidence_revision=args.evidence_revision,
        map_path=map_path,
        jobs_root=args.jobs_dir,
    )
    print(json.dumps(res, indent=2))
    action = res.get("action")
    if action == "rejudge_once":
        return EXIT_REJUDGE_ONCE
    if action == "recapture_required":
        return EXIT_RECAPTURE_REQUIRED
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build isolated blind observation + two-judge paired comparison jobs and reconcile verdicts."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_prep = sub.add_parser("prepare", help="Stage paired frames and generate blind observer + gated 2-judge prompts.")
    p_prep.add_argument("--session-dir", required=True)
    p_prep.add_argument("--source-captures", required=True, help="Directory holding source captures or native run-<N>.")
    p_prep.add_argument("--app-run-dir", default=None, help="Native ui-capture run-<N> directory.")
    p_prep.add_argument("--app-captures", default=None, help="Alternative directory of pre-captured app frames.")
    p_prep.add_argument("--out-dir", default=None)
    p_prep.add_argument("--include-implemented", action="store_true")
    p_prep.add_argument(
        "--read-tool",
        default=None,
        help="Optional override for image read tool (defaults from platform adapter_runtime.json or read_file).",
    )
    p_prep.set_defaults(func=cmd_prepare)

    p_rec = sub.add_parser(
        "reconcile",
        help="Reconcile Judge 1 and Judge 2 verdicts (exit 11 on split re-judge, exit 14 on capture_mismatch).",
    )
    p_rec.add_argument("--session-dir", default=None)
    p_rec.add_argument("--behaviors", default=None)
    p_rec.add_argument("--map", default=None)
    p_rec.add_argument("--jobs-dir", default=None)
    p_rec.add_argument("--behavior-id", required=True)
    p_rec.add_argument(
        "--evidence-revision",
        default=None,
        help="Exact prepared evidence_revision digest for scalar --judgeN-verdict calls (required when not embedded in --judgeN-json).",
    )
    p_rec.add_argument("--judge1-verdict", default=None)
    p_rec.add_argument("--judge1-note", default="")
    p_rec.add_argument("--judge1-json", default=None, help="Structured JSON string or file path from Judge 1.")
    p_rec.add_argument("--judge2-verdict", default=None)
    p_rec.add_argument("--judge2-note", default="")
    p_rec.add_argument("--judge2-json", default=None, help="Structured JSON string or file path from Judge 2.")
    p_rec.add_argument("--tiebreaker-verdict", default=None)
    p_rec.add_argument("--tiebreaker-note", default="")
    p_rec.add_argument("--tiebreaker-json", default=None, help="Structured JSON string or file path from Tiebreaker.")
    p_rec.set_defaults(func=cmd_reconcile)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
