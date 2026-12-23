"""Command-line interface for standalone defect tracking (`<session_dir>/defects.json`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from _autorefine.ledger import (
    VALID_DEFECT_CATEGORIES,
    VALID_DEFECT_SEVERITIES,
    VALID_DEFECT_STATUSES,
    init_defects_file,
    load_defects,
    record_defect,
    summarize_defects,
)


def _resolve_defects_path(args: argparse.Namespace) -> str:
    if getattr(args, "defects", None):
        return os.path.abspath(args.defects)
    return os.path.abspath(os.path.join(args.session_dir, "defects.json"))


def _parse_json_list(raw: str | None, flag_name: str) -> list[Any] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return []
    parsed = json.load(open(stripped, "r", encoding="utf-8")) if os.path.isfile(stripped) else json.loads(stripped)
    if not isinstance(parsed, list):
        raise ValueError(f"{flag_name} must decode to a JSON array.")
    return parsed


def _split_csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [x.strip() for x in raw.split(",") if x.strip()]


def cmd_init(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    payload = init_defects_file(path, force_reset=args.force_reset)
    print(json.dumps({"defects_path": path, **payload}, indent=2))
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    wc_json = _parse_json_list(args.what_changed_json, "--what-changed-json")
    wc_items = (
        list(wc_json or []) + list(args.what_changed or [])
        if (wc_json is not None or args.what_changed is not None)
        else None
    )
    entry = record_defect(
        path,
        defect_id=args.defect_id,
        title=args.title,
        category=args.category,
        severity=args.severity,
        status=args.status,
        node_ids=_split_csv(args.node_ids),
        edge_ids=_split_csv(args.edge_ids),
        behavior_ids=_split_csv(args.behavior_ids),
        source_frame=args.source_frame,
        source_note=args.source_note,
        before_frame=args.before_frame,
        before_video=args.before_video,
        before_start=args.before_start,
        before_end=args.before_end,
        before_run=args.before_run,
        before_note=args.before_note,
        before_annotations=_parse_json_list(args.before_annotations_json, "--before-annotations-json"),
        after_frame=args.after_frame,
        after_video=args.after_video,
        after_start=args.after_start,
        after_end=args.after_end,
        after_run=args.after_run,
        after_note=args.after_note,
        after_annotations=_parse_json_list(args.after_annotations_json, "--after-annotations-json"),
        annotations=_parse_json_list(args.annotations_json, "--annotations-json"),
        what_changed=wc_items,
        fix_summary=args.fix_summary,
        changed_files=_split_csv(args.changed_files),
        round_id=args.round_id,
        wave=args.wave,
        overwrite_before=args.overwrite_before,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    defects = load_defects(path)
    if args.status:
        defects = [d for d in defects if str(d.get("status") or "").lower() == args.status]
    print(json.dumps({"defects_path": path, "count": len(defects), "defects": defects}, indent=2))
    return 0


def cmd_summarize(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    print(json.dumps({"defects_path": path, **summarize_defects(path)}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage standalone defects in <session_dir>/defects.json.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize <session_dir>/defects.json.")
    p_init.add_argument("--session-dir", default=".")
    p_init.add_argument("--defects", default=None)
    p_init.add_argument("--force-reset", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_rec = sub.add_parser("record", help="Create or update a defect with before/after evidence.")
    p_rec.add_argument("--session-dir", default=".")
    p_rec.add_argument("--defects", default=None)
    p_rec.add_argument("--defect-id", required=True)
    p_rec.add_argument("--title", default=None)
    p_rec.add_argument("--category", default=None, choices=list(VALID_DEFECT_CATEGORIES))
    p_rec.add_argument("--severity", default=None, choices=list(VALID_DEFECT_SEVERITIES))
    p_rec.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES))
    p_rec.add_argument("--node-ids", default=None, help="Comma-separated state node IDs.")
    p_rec.add_argument("--edge-ids", default=None, help="Comma-separated edge IDs.")
    p_rec.add_argument("--behavior-ids", default=None, help="Comma-separated behavior IDs.")
    p_rec.add_argument("--source-frame", default=None)
    p_rec.add_argument("--source-note", default=None)
    p_rec.add_argument("--before-frame", default=None)
    p_rec.add_argument("--before-video", default=None)
    p_rec.add_argument("--before-start", type=float, default=None)
    p_rec.add_argument("--before-end", type=float, default=None)
    p_rec.add_argument("--before-run", default=None)
    p_rec.add_argument("--before-note", default=None)
    p_rec.add_argument("--before-annotations-json", default=None)
    p_rec.add_argument("--after-frame", default=None)
    p_rec.add_argument("--after-video", default=None)
    p_rec.add_argument("--after-start", type=float, default=None)
    p_rec.add_argument("--after-end", type=float, default=None)
    p_rec.add_argument("--after-run", default=None)
    p_rec.add_argument("--after-note", default=None)
    p_rec.add_argument("--after-annotations-json", default=None)
    p_rec.add_argument("--annotations-json", default=None)
    p_rec.add_argument("--what-changed", action="append", default=None)
    p_rec.add_argument("--what-changed-json", default=None)
    p_rec.add_argument("--fix-summary", default=None)
    p_rec.add_argument("--changed-files", default=None)
    p_rec.add_argument("--round-id", default=None)
    p_rec.add_argument("--wave", type=int, default=None)
    p_rec.add_argument("--overwrite-before", action="store_true")
    p_rec.set_defaults(func=cmd_record)

    p_list = sub.add_parser("list", help="List tracked defects.")
    p_list.add_argument("--session-dir", default=".")
    p_list.add_argument("--defects", default=None)
    p_list.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES))
    p_list.set_defaults(func=cmd_list)

    p_sum = sub.add_parser("summarize", help="Summarize defect counts and open items.")
    p_sum.add_argument("--session-dir", default=".")
    p_sum.add_argument("--defects", default=None)
    p_sum.set_defaults(func=cmd_summarize)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
