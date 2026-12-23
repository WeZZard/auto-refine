"""Command-line interface for observed BDD behaviors (`<session_dir>/behaviors.json`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from _autorefine.ledger import (
    CLI_MUTABLE_BEHAVIOR_STATUSES,
    init_behaviors_file,
    record_app_observation,
    record_behavior_verdict,
    summarize_behaviors,
    upsert_behavior,
)


def _resolve_behaviors_path(args: argparse.Namespace) -> str:
    if getattr(args, "behaviors", None):
        return os.path.abspath(args.behaviors)
    return os.path.abspath(os.path.join(args.session_dir, "behaviors.json"))


def _parse_json_object(raw: str | None, flag_name: str) -> dict[str, Any] | None:
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    parsed = json.load(open(stripped, "r", encoding="utf-8")) if os.path.isfile(stripped) else json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must decode to a JSON object.")
    return parsed


def cmd_init(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    payload = init_behaviors_file(path, force_reset=args.force_reset)
    print(json.dumps({"behaviors_path": path, **payload}, indent=2))
    return 0


def cmd_upsert(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    frames = [f.strip() for f in (args.source_frames or "").split(",") if f.strip()]
    entry = upsert_behavior(
        path,
        behavior_id=args.behavior_id,
        edge_id=args.edge_id,
        title=args.title,
        given=args.given,
        when=args.when,
        then_source=args.then_source,
        environment=_parse_json_object(args.environment_json, "--environment-json"),
        dataset_id=args.dataset_id,
        source_frames=frames,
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage observed BDD behaviors in <session_dir>/behaviors.json.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize <session_dir>/behaviors.json.")
    p_init.add_argument("--session-dir", default=".")
    p_init.add_argument("--behaviors", default=None)
    p_init.add_argument("--force-reset", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_up = sub.add_parser("upsert", help="Add or update an observed BDD behavior.")
    p_up.add_argument("--session-dir", default=".")
    p_up.add_argument("--behaviors", default=None)
    p_up.add_argument("--behavior-id", required=True)
    p_up.add_argument("--edge-id", required=True)
    p_up.add_argument("--title", required=True)
    p_up.add_argument("--given", required=True)
    p_up.add_argument("--when", required=True)
    p_up.add_argument("--then-source", required=True)
    p_up.add_argument("--environment-json", default=None)
    p_up.add_argument("--dataset-id", default=None)
    p_up.add_argument("--source-frames", required=True, help="Comma-separated captured source frame paths.")
    p_up.add_argument("--motion-summary", default="")
    p_up.add_argument("--source-fingerprint", default="")
    p_up.set_defaults(func=cmd_upsert)

    p_obs = sub.add_parser("record-app-observation", help="Record blind destination observation.")
    p_obs.add_argument("--session-dir", default=".")
    p_obs.add_argument("--behaviors", default=None)
    p_obs.add_argument("--behavior-id", required=True)
    p_obs.add_argument("--then-app", required=True)
    p_obs.add_argument("--app-frames", required=True, help="Comma-separated observed app frame paths.")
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

    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
