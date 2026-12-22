"""Command-line interface for observed behaviors, interaction pairs, re-sync diffs, and divergences."""

from __future__ import annotations

import argparse
import json
import os
import sys

from _autorefine.common import load_json
from _autorefine.ledger import (
    CLI_MUTABLE_BEHAVIOR_STATUSES,
    VALID_BEHAVIOR_ASPECTS,
    VALID_BEHAVIOR_ORIGINS,
    init_behaviors_file,
    record_app_observation,
    record_behavior_verdict,
    summarize_behaviors,
    upsert_behavior,
)
from _autorefine.map import record_divergence, upsert_unmatched_interaction
from _autorefine.workflows import sync_from_previous_session


def _resolve_behaviors_path(args: argparse.Namespace) -> str:
    if getattr(args, "behaviors", None):
        return os.path.abspath(args.behaviors)
    return os.path.abspath(os.path.join(args.session_dir, "behaviors.json"))


def cmd_init_behaviors(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    payload = init_behaviors_file(
        path,
        source_label=args.source_label,
        app_label=args.app_label,
        force_reset=args.force_reset,
    )
    print(json.dumps({"behaviors_path": path, **payload}, indent=2))
    return 0


def cmd_upsert_behavior(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    frames = [f.strip() for f in (args.source_frames or "").split(",") if f.strip()]
    entry = upsert_behavior(
        path,
        behavior_id=args.behavior_id,
        scenario_id=args.scenario_id,
        pair_id=args.pair_id,
        origin=args.origin,
        aspect=args.aspect,
        title=args.title,
        given=args.given,
        when=args.when,
        then_source=args.then_source,
        source_frames=frames,
        document_ref=args.document_ref,
        motion_summary=args.motion_summary,
        source_fingerprint=args.source_fingerprint,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_record_app_obs(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    frames = [f.strip() for f in (args.app_frames or "").split(",") if f.strip()]
    entry = record_app_observation(
        path,
        behavior_id=args.behavior_id,
        then_app=args.then_app,
        app_frames=frames,
        observer_id=args.observer_id,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_record_verdict(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    judges = json.loads(args.judges_json) if args.judges_json else None
    entry = record_behavior_verdict(
        path,
        behavior_id=args.behavior_id,
        status=args.status,
        verdict_note=args.note,
        judges=judges,
        _internal_verified_reconcile=False,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_summarize(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    summary = summarize_behaviors(path)
    if summary is None:
        print(json.dumps({"present": False, "behaviors_path": path}, indent=2))
        return 0
    print(json.dumps({"present": True, "behaviors_path": path, **summary}, indent=2))
    return 0


def cmd_sync_diff(args: argparse.Namespace) -> int:
    res = sync_from_previous_session(
        prev_behaviors_path=args.prev_behaviors,
        curr_behaviors_path=args.curr_behaviors,
        prev_capture_dir=args.prev_captures,
        curr_capture_dir=args.curr_captures,
        prev_map_path=args.prev_map,
        curr_map_path=args.curr_map,
    )
    print(json.dumps(res, indent=2))
    return 0


def cmd_record_div(args: argparse.Namespace) -> int:
    files = [f.strip() for f in (args.changed_files or "").split(",") if f.strip()]
    entry = record_divergence(
        args.map,
        divergence_id=args.divergence_id,
        scenario_id=args.scenario_id,
        summary=args.summary,
        rationale=args.rationale,
        backport_suggestion=args.backport_suggestion,
        path_id=args.path_id,
        defect_id=args.defect_id,
        changed_files=files,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_list_div(args: argparse.Namespace) -> int:
    data = load_json(args.map)
    divs = [d for d in (data.get("divergences") or []) if isinstance(d, dict)]
    if args.scenario_id:
        divs = [d for d in divs if d.get("scenario_id") == args.scenario_id]
    print(json.dumps({"count": len(divs), "divergences": divs}, indent=2))
    return 0


def cmd_upsert_unmatched(args: argparse.Namespace) -> int:
    entry = upsert_unmatched_interaction(
        args.map,
        pair_id=args.pair_id,
        scenario_id=args.scenario_id,
        description=args.description,
        source_action=args.source_action,
        reason=args.reason,
    )
    print(json.dumps(entry, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage observed behaviors, interaction pairs, re-sync diffs, and app-only divergences."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ib = sub.add_parser("init-behaviors", help="Initialize <session_dir>/behaviors.json (idempotent unless --force-reset).")
    p_ib.add_argument("--session-dir", default=".")
    p_ib.add_argument("--behaviors", default=None)
    p_ib.add_argument("--source-label", default="wireframe")
    p_ib.add_argument("--app-label", default="app")
    p_ib.add_argument("--force-reset", action="store_true")
    p_ib.set_defaults(func=cmd_init_behaviors)

    p_ub = sub.add_parser("upsert-behavior", help="Add or update an observed behavior from the source prototype.")
    p_ub.add_argument("--session-dir", default=".")
    p_ub.add_argument("--behaviors", default=None)
    p_ub.add_argument("--behavior-id", required=True)
    p_ub.add_argument("--scenario-id", required=True)
    p_ub.add_argument("--pair-id", default=None)
    p_ub.add_argument("--origin", choices=list(VALID_BEHAVIOR_ORIGINS), default="recorded_operation")
    p_ub.add_argument("--aspect", choices=list(VALID_BEHAVIOR_ASPECTS), default="composite")
    p_ub.add_argument("--title", required=True)
    p_ub.add_argument("--given", required=True)
    p_ub.add_argument("--when", required=True)
    p_ub.add_argument("--then-source", required=True)
    p_ub.add_argument("--source-frames", default="", help="Comma-separated image filenames or paths.")
    p_ub.add_argument("--document-ref", default="", help="Document citation when --origin explicit_document.")
    p_ub.add_argument("--motion-summary", default="")
    p_ub.add_argument("--source-fingerprint", default="")
    p_ub.set_defaults(func=cmd_upsert_behavior)

    p_obs = sub.add_parser("record-app-observation", help="Record blind app behavior observation.")
    p_obs.add_argument("--session-dir", default=".")
    p_obs.add_argument("--behaviors", default=None)
    p_obs.add_argument("--behavior-id", required=True)
    p_obs.add_argument("--then-app", required=True)
    p_obs.add_argument(
        "--app-frames",
        required=True,
        help="Comma-separated observed app image filenames or paths (at least one required).",
    )
    p_obs.add_argument("--observer-id", default="blind-app-observer")
    p_obs.set_defaults(func=cmd_record_app_obs)

    p_ver = sub.add_parser("record-verdict", help="Record non-completing behavior status (pending, missing, unresolved).")
    p_ver.add_argument("--session-dir", default=".")
    p_ver.add_argument("--behaviors", default=None)
    p_ver.add_argument("--behavior-id", required=True)
    p_ver.add_argument("--status", choices=list(CLI_MUTABLE_BEHAVIOR_STATUSES), required=True)
    p_ver.add_argument("--note", default="")
    p_ver.add_argument("--judges-json", default=None)
    p_ver.set_defaults(func=cmd_record_verdict)

    p_sum = sub.add_parser("summarize", help="Print JSON summary of observed behaviors and judge agreement.")
    p_sum.add_argument("--session-dir", default=".")
    p_sum.add_argument("--behaviors", default=None)
    p_sum.set_defaults(func=cmd_summarize)

    p_sync = sub.add_parser("sync-diff", help="Diff new source captures/behaviors against a previous session.")
    p_sync.add_argument("--prev-behaviors", required=True)
    p_sync.add_argument("--curr-behaviors", required=True)
    p_sync.add_argument("--prev-captures", default=None)
    p_sync.add_argument("--curr-captures", default=None)
    p_sync.add_argument("--prev-map", default=None)
    p_sync.add_argument("--curr-map", default=None)
    p_sync.set_defaults(func=cmd_sync_diff)

    p_div = sub.add_parser("record-divergence", help="Record an intentional app-only fix and prototype back-port item.")
    p_div.add_argument("--map", required=True)
    p_div.add_argument("--divergence-id", required=True)
    p_div.add_argument("--scenario-id", required=True)
    p_div.add_argument("--summary", required=True)
    p_div.add_argument("--rationale", default="")
    p_div.add_argument("--backport-suggestion", default="")
    p_div.add_argument("--path-id", default="")
    p_div.add_argument("--defect-id", default="")
    p_div.add_argument("--changed-files", default="")
    p_div.set_defaults(func=cmd_record_div)

    p_ldiv = sub.add_parser("list-divergences", help="List recorded app-only divergences.")
    p_ldiv.add_argument("--map", required=True)
    p_ldiv.add_argument("--scenario-id", default="")
    p_ldiv.set_defaults(func=cmd_list_div)

    p_unm = sub.add_parser("upsert-unmatched", help="Record an unmatched source interaction on exploration_map.json.")
    p_unm.add_argument("--map", required=True)
    p_unm.add_argument("--pair-id", required=True)
    p_unm.add_argument("--scenario-id", required=True)
    p_unm.add_argument("--description", required=True)
    p_unm.add_argument("--source-action", required=True)
    p_unm.add_argument("--reason", default="Not yet implemented in the target app.")
    p_unm.set_defaults(func=cmd_upsert_unmatched)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
