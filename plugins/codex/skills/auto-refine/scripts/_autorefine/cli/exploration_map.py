"""Command-line interface for single-rooted exploration paths and Before/After evidence."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from _autorefine.map import (
    VALID_DEFECT_CATEGORIES,
    VALID_DEFECT_SEVERITIES,
    VALID_DEFECT_STATUSES,
    VALID_PATH_STATUSES,
    VALID_PRIORITIES,
    delete_path,
    delete_screen,
    init_exploration_map,
    record_baseline,
    record_defect,
    record_final,
    set_path_status,
    set_root_screen,
    summarize_map,
    upsert_path,
    upsert_round,
    upsert_screen,
    validate_map,
)


def _parse_json_list_arg(raw: str | None, flag_name: str = "--steps-json") -> list[Any] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return []
    parsed = json.load(open(stripped, "r", encoding="utf-8")) if os.path.isfile(stripped) else json.loads(stripped)
    if not isinstance(parsed, list):
        raise ValueError(f"{flag_name} must decode to a JSON array")
    return parsed


def _parse_json_object_arg(raw: str | None, flag_name: str = "--conditions-json") -> dict[str, Any] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return {}
    parsed = json.load(open(stripped, "r", encoding="utf-8")) if os.path.isfile(stripped) else json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must decode to a JSON object")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage single-rooted autonomous exploration paths and Before/After evidence for auto-refine."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize exploration_map.json with a required single root screen.")
    p_init.add_argument("--map", required=True)
    p_init.add_argument("--session-id", required=True)
    p_init.add_argument("--app-name", required=True)
    p_init.add_argument("--platform", required=True)
    p_init.add_argument("--root-screen", required=True)
    p_init.add_argument("--root-title", default=None)
    p_init.add_argument("--discovery-source", action="append", default=[])
    p_init.add_argument("--force", action="store_true")

    p_root = sub.add_parser("set-root-screen", help="Switch root_screen while preserving connectivity.")
    p_root.add_argument("--map", required=True)
    p_root.add_argument("--root-screen", required=True)
    p_root.add_argument("--title", default=None)
    p_root.add_argument("--auto-direct-entry-prev-root", action="store_true")

    p_scr = sub.add_parser("upsert-screen", help="Create or update a canonical screen node.")
    p_scr.add_argument("--map", required=True)
    p_scr.add_argument("--screen-id", required=True)
    p_scr.add_argument("--title", required=True)
    p_scr.add_argument("--description", default="")
    p_scr.add_argument("--accessibility-summary", default="")
    p_scr.add_argument("--sample-frame", default=None)

    p_del_scr = sub.add_parser("delete-screen", help="Delete an unreferenced non-root screen node.")
    p_del_scr.add_argument("--map", required=True)
    p_del_scr.add_argument("--screen-id", required=True)

    p_path = sub.add_parser("upsert-path", help="Create or update an exploration path.")
    p_path.add_argument("--map", required=True)
    p_path.add_argument("--path-id", required=True)
    p_path.add_argument("--title", required=True)
    p_path.add_argument("--priority", default="P1", choices=list(VALID_PRIORITIES))
    p_path.add_argument("--status", default="pending", choices=list(VALID_PATH_STATUSES))
    p_path.add_argument("--entry-screen", default="")
    p_path.add_argument("--focus-screen", default=None)
    p_path.add_argument("--discovery-source", default="accessibility_tree")
    p_path.add_argument("--steps-json", default=None)
    p_path.add_argument("--conditions-json", default=None)
    p_path.add_argument("--tags", default=None)
    direct_grp = p_path.add_mutually_exclusive_group()
    direct_grp.add_argument("--direct-entry", dest="direct_entry", action="store_true", default=None)
    direct_grp.add_argument("--no-direct-entry", dest="direct_entry", action="store_false")

    p_del_path = sub.add_parser("delete-path", help="Delete an exploration path without breaking downstream paths.")
    p_del_path.add_argument("--map", required=True)
    p_del_path.add_argument("--path-id", required=True)
    p_del_path.add_argument("--prune-orphan-screens", action="store_true")

    p_st = sub.add_parser("set-path-status", help="Set exploration path status.")
    p_st.add_argument("--map", required=True)
    p_st.add_argument("--path-id", required=True)
    p_st.add_argument("--status", required=True, choices=list(VALID_PATH_STATUSES))

    p_base = sub.add_parser("record-baseline", help="Record entrance overview before-campaign baseline.")
    p_base.add_argument("--map", required=True)
    p_base.add_argument("--path-id", required=True)
    p_base.add_argument("--overview-frame", required=True)
    p_base.add_argument("--run-dir", default="")
    p_base.add_argument("--case-id", default="")
    p_base.add_argument("--video", default=None)
    p_base.add_argument("--note", default="")
    p_base.add_argument("--force", action="store_true")
    p_base.add_argument("--round-id", default=None)
    p_base.add_argument("--source-frame", default=None)
    p_base.add_argument("--source-note", default="")

    p_fin = sub.add_parser("record-final", help="Record entrance overview verified final snapshot.")
    p_fin.add_argument("--map", required=True)
    p_fin.add_argument("--path-id", required=True)
    p_fin.add_argument("--overview-frame", required=True)
    p_fin.add_argument("--run-dir", default="")
    p_fin.add_argument("--case-id", default="")
    p_fin.add_argument("--video", default=None)
    p_fin.add_argument("--note", default="")
    p_fin.add_argument("--round-id", default=None)

    p_rnd = sub.add_parser("record-round", help="Create or update a refinement round entry on the shared map.")
    p_rnd.add_argument("--map", required=True)
    p_rnd.add_argument("--round-id", required=True)
    p_rnd.add_argument("--round-index", type=int, default=None)
    p_rnd.add_argument("--wave", type=int, default=None)
    p_rnd.add_argument("--path-id", default=None)
    p_rnd.add_argument("--path-ids", default=None)
    p_rnd.add_argument("--status", default=None)
    p_rnd.add_argument("--duration-sec", type=float, default=None)
    p_rnd.add_argument("--run-dir", default=None)
    p_rnd.add_argument("--defect-ids", default=None)
    p_rnd.add_argument("--notes", default=None)
    p_rnd.add_argument("--recorded-at", default=None)

    p_def = sub.add_parser("record-defect", help="Record or update defect before/after evidence.")
    p_def.add_argument("--map", required=True)
    p_def.add_argument("--path-id", required=True)
    p_def.add_argument("--defect-id", required=True)
    p_def.add_argument("--title", default=None)
    p_def.add_argument("--category", default=None, choices=list(VALID_DEFECT_CATEGORIES))
    p_def.add_argument("--severity", default=None, choices=list(VALID_DEFECT_SEVERITIES))
    p_def.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES))
    p_def.add_argument("--scene-screen", default=None)
    p_def.add_argument("--step-index", type=int, default=None)
    p_def.add_argument("--before-frame", default=None)
    p_def.add_argument("--before-video", default=None)
    p_def.add_argument("--before-start", type=float, default=None)
    p_def.add_argument("--before-end", type=float, default=None)
    p_def.add_argument("--before-run", default=None)
    p_def.add_argument("--before-note", default=None)
    p_def.add_argument("--after-frame", default=None)
    p_def.add_argument("--after-video", default=None)
    p_def.add_argument("--after-start", type=float, default=None)
    p_def.add_argument("--after-end", type=float, default=None)
    p_def.add_argument("--after-run", default=None)
    p_def.add_argument("--after-note", default=None)
    p_def.add_argument("--what-changed", action="append", default=None)
    p_def.add_argument("--what-changed-json", default=None)
    p_def.add_argument("--fix-summary", default=None)
    p_def.add_argument("--changed-files", default=None)
    p_def.add_argument("--annotations-json", default=None)
    p_def.add_argument("--overwrite-before", action="store_true")
    p_def.add_argument("--round-id", default=None)
    p_def.add_argument("--wave", type=int, default=None)
    p_def.add_argument("--source-frame", default=None)
    p_def.add_argument("--source-note", default=None)

    p_val = sub.add_parser("validate", help="Validate single-root connectivity and schema invariants.")
    p_val.add_argument("--map", required=True)

    p_sum = sub.add_parser("summary", help="Print JSON summary of exploration map.")
    p_sum.add_argument("--map", required=True)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        if args.command == "init":
            out = init_exploration_map(
                args.map, args.session_id, args.app_name, args.platform, args.root_screen,
                root_title=args.root_title, discovery_sources=args.discovery_source, force=args.force,
            )
        elif args.command == "set-root-screen":
            out = set_root_screen(args.map, args.root_screen, title=args.title, auto_direct_entry_prev_root=args.auto_direct_entry_prev_root)
        elif args.command == "upsert-screen":
            out = upsert_screen(args.map, args.screen_id, args.title, args.description, args.accessibility_summary, args.sample_frame)
        elif args.command == "delete-screen":
            out = delete_screen(args.map, args.screen_id)
        elif args.command == "upsert-path":
            out = upsert_path(
                args.map, args.path_id, args.title, priority=args.priority, status=args.status,
                entry_screen=args.entry_screen, discovery_source=args.discovery_source,
                steps=_parse_json_list_arg(args.steps_json, "--steps-json"),
                direct_entry=args.direct_entry, focus_screen=args.focus_screen,
                conditions=_parse_json_object_arg(args.conditions_json, "--conditions-json"), tags=args.tags,
            )
        elif args.command == "delete-path":
            out = delete_path(args.map, args.path_id, prune_orphan_screens=args.prune_orphan_screens)
        elif args.command == "set-path-status":
            out = set_path_status(args.map, args.path_id, args.status)
        elif args.command == "record-baseline":
            out = record_baseline(
                args.map, args.path_id, args.overview_frame, run_dir=args.run_dir, case_id=args.case_id,
                video=args.video, note=args.note, force=args.force, round_id=args.round_id,
                source_frame=args.source_frame, source_note=args.source_note,
            )
        elif args.command == "record-final":
            out = record_final(
                args.map, args.path_id, args.overview_frame, run_dir=args.run_dir, case_id=args.case_id,
                video=args.video, note=args.note, round_id=args.round_id,
            )
        elif args.command == "record-round":
            pids = [p.strip() for p in args.path_ids.split(",") if p.strip()] if args.path_ids else None
            dids = [d.strip() for d in args.defect_ids.split(",") if d.strip()] if args.defect_ids else None
            out = upsert_round(
                args.map, args.round_id, round_index=args.round_index, wave=args.wave, path_id=args.path_id,
                path_ids=pids, status=args.status, duration_sec=args.duration_sec, run_dir=args.run_dir,
                defect_ids=dids, notes=args.notes, recorded_at=args.recorded_at,
            )
        elif args.command == "record-defect":
            changed = [c.strip() for c in args.changed_files.split(",") if c.strip()] if args.changed_files is not None else None
            wc_json = _parse_json_list_arg(args.what_changed_json, "--what-changed-json")
            wc_items = (list(wc_json or []) + list(args.what_changed or [])) if (wc_json is not None or args.what_changed is not None) else None
            out = record_defect(
                args.map, args.path_id, args.defect_id, title=args.title, category=args.category,
                severity=args.severity, status=args.status, scene_screen=args.scene_screen,
                step_index=args.step_index, before_frame=args.before_frame, before_video=args.before_video,
                before_start=args.before_start, before_end=args.before_end, before_run=args.before_run,
                before_note=args.before_note, after_frame=args.after_frame, after_video=args.after_video,
                after_start=args.after_start, after_end=args.after_end, after_run=args.after_run,
                after_note=args.after_note, what_changed=wc_items, fix_summary=args.fix_summary,
                changed_files=changed, annotations=_parse_json_list_arg(args.annotations_json, "--annotations-json"),
                overwrite_before=args.overwrite_before, round_id=args.round_id, wave=args.wave,
                source_frame=args.source_frame, source_note=args.source_note,
            )
        elif args.command == "validate":
            diag = validate_map(args.map)
            print(json.dumps(diag, indent=2))
            return 0 if diag["valid"] else 2
        elif args.command == "summary":
            out = summarize_map(args.map)
        else:
            return 1
        print(json.dumps(out, indent=2))
        return 0
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
