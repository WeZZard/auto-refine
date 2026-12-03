#!/usr/bin/env python3
"""
Exploration path map and Before/After evidence ledger for auto-refine sessions.

Maintains `<session_dir>/exploration_map.json` with screens, exploration paths,
per-path whole-flow baseline/final snapshots, and per-defect before/after
static and motion evidence. Designed for autonomous discovery via live
Accessibility Trees, design documents, source code, and existing tests.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from typing import Any

MAP_VERSION = 1
VALID_PRIORITIES = ("P0", "P1", "P2")
VALID_PATH_STATUSES = ("pending", "in_progress", "passed", "deferred", "skipped")
VALID_DEFECT_CATEGORIES = ("static", "motion")
VALID_DEFECT_SEVERITIES = ("high", "medium", "low")
VALID_DEFECT_STATUSES = ("open", "fixed", "deferred")
VALID_ANNOTATION_SIDES = ("both", "before", "after")
VALID_ANNOTATION_SOURCES = ("audit", "diff")


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_map(path: str) -> dict[str, Any]:
    """Load an exploration_map.json file from disk."""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_map(path: str, payload: dict[str, Any]) -> None:
    """Atomically write an exploration_map.json payload to disk."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload["updated_at"] = utc_now_iso()
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


def _ensure_screen(
    data: dict[str, Any],
    screen_id: str,
    title: str | None = None,
) -> dict[str, Any]:
    """Return an existing screen entry or create a minimal node for graph continuity."""
    sid = screen_id.strip()
    if not sid:
        raise ValueError("screen_id must not be empty")
    screens: list[dict[str, Any]] = data.setdefault("screens", [])
    for scr in screens:
        if scr.get("screen_id") == sid:
            return scr
    created = {
        "screen_id": sid,
        "title": title.strip() if title and title.strip() else sid.replace("-", " ").replace("_", " ").title(),
        "description": "",
        "accessibility_summary": "",
        "sample_frame": None,
    }
    screens.append(created)
    return created


def _find_path(data: dict[str, Any], path_id: str) -> dict[str, Any]:
    """Locate an exploration path by path_id or raise KeyError."""
    for item in data.get("paths", []):
        if item.get("path_id") == path_id:
            return item
    raise KeyError(f"Exploration path not found: {path_id}")


def init_exploration_map(
    map_path: str,
    session_id: str,
    app_name: str,
    platform: str,
    discovery_sources: list[str] | None = None,
) -> dict[str, Any]:
    """Initialize `<session_dir>/exploration_map.json`."""
    now = utc_now_iso()
    sources = [s.strip() for s in (discovery_sources or []) if s.strip()]
    if not sources:
        sources = ["accessibility_tree", "design_spec", "source_code"]
    payload: dict[str, Any] = {
        "version": MAP_VERSION,
        "session_id": session_id,
        "app_name": app_name,
        "platform": platform,
        "created_at": now,
        "updated_at": now,
        "discovery_sources": sources,
        "screens": [],
        "paths": [],
    }
    save_map(map_path, payload)
    return payload


def upsert_screen(
    map_path: str,
    screen_id: str,
    title: str,
    description: str = "",
    accessibility_summary: str = "",
    sample_frame: str | None = None,
) -> dict[str, Any]:
    """Create or update a screen node in `exploration_map.json`."""
    data = load_map(map_path)
    scr = _ensure_screen(data, screen_id, title=title)
    if title.strip():
        scr["title"] = title.strip()
    if description:
        scr["description"] = description
    if accessibility_summary:
        scr["accessibility_summary"] = accessibility_summary
    if sample_frame is not None:
        scr["sample_frame"] = sample_frame
    save_map(map_path, data)
    return scr


def _normalize_steps(raw_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize ordered exploration steps with consecutive 1-based step_index."""
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_steps, start=1):
        step = {
            "step_index": int(raw.get("step_index") or idx),
            "from_screen": str(raw.get("from_screen") or "").strip(),
            "to_screen": str(raw.get("to_screen") or "").strip(),
            "action": str(raw.get("action") or "").strip(),
            "accessibility_target": str(raw.get("accessibility_target") or "").strip(),
            "expected_outcome": str(raw.get("expected_outcome") or "").strip(),
        }
        normalized.append(step)
    return normalized


def upsert_path(
    map_path: str,
    path_id: str,
    title: str,
    priority: str = "P1",
    status: str = "pending",
    entry_screen: str = "",
    discovery_source: str = "accessibility_tree",
    steps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Create or update an exploration path and auto-register any referenced screens."""
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"Invalid priority '{priority}'; expected one of {VALID_PRIORITIES}")
    if status not in VALID_PATH_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_PATH_STATUSES}")

    data = load_map(map_path)
    norm_steps = _normalize_steps(steps or [])

    resolved_entry = entry_screen.strip()
    if not resolved_entry and norm_steps and norm_steps[0]["from_screen"]:
        resolved_entry = norm_steps[0]["from_screen"]
    if resolved_entry:
        _ensure_screen(data, resolved_entry)
    for step in norm_steps:
        if step["from_screen"]:
            _ensure_screen(data, step["from_screen"])
        if step["to_screen"]:
            _ensure_screen(data, step["to_screen"])

    paths: list[dict[str, Any]] = data.setdefault("paths", [])
    existing: dict[str, Any] | None = None
    for item in paths:
        if item.get("path_id") == path_id:
            existing = item
            break

    if existing is None:
        entry: dict[str, Any] = {
            "path_id": path_id,
            "title": title,
            "priority": priority,
            "status": status,
            "entry_screen": resolved_entry,
            "discovery_source": discovery_source,
            "steps": norm_steps,
            "baseline": None,
            "final": None,
            "defects": [],
        }
        paths.append(entry)
    else:
        if title:
            existing["title"] = title
        existing["priority"] = priority
        existing["status"] = status
        if resolved_entry:
            existing["entry_screen"] = resolved_entry
        if discovery_source:
            existing["discovery_source"] = discovery_source
        if steps is not None:
            existing["steps"] = norm_steps
        entry = existing

    save_map(map_path, data)
    return entry


def set_path_status(map_path: str, path_id: str, status: str) -> dict[str, Any]:
    """Update the status of an exploration path."""
    if status not in VALID_PATH_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_PATH_STATUSES}")
    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    path_entry["status"] = status
    save_map(map_path, data)
    return path_entry


def record_baseline(
    map_path: str,
    path_id: str,
    overview_frame: str,
    run_dir: str = "",
    case_id: str = "",
    video: str | None = None,
    note: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """
    Record the initial whole-path baseline snapshot.

    Preserves the first recorded baseline unless `force=True` so subsequent
    retry captures never overwrite the original "Before" state.
    """
    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    if path_entry.get("baseline") is not None and not force:
        return {
            "preserved": True,
            "path_id": path_id,
            "baseline": path_entry["baseline"],
        }

    snapshot = {
        "run_dir": run_dir,
        "case_id": case_id,
        "overview_frame": overview_frame,
        "video": video,
        "note": note,
        "recorded_at": utc_now_iso(),
    }
    path_entry["baseline"] = snapshot
    save_map(map_path, data)
    return {
        "preserved": False,
        "path_id": path_id,
        "baseline": snapshot,
    }


def record_final(
    map_path: str,
    path_id: str,
    overview_frame: str,
    run_dir: str = "",
    case_id: str = "",
    video: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Record or refresh the final verified whole-path snapshot."""
    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    snapshot = {
        "run_dir": run_dir,
        "case_id": case_id,
        "overview_frame": overview_frame,
        "video": video,
        "note": note,
        "recorded_at": utc_now_iso(),
    }
    path_entry["final"] = snapshot
    save_map(map_path, data)
    return {
        "path_id": path_id,
        "final": snapshot,
    }


def _build_evidence_dict(
    existing: dict[str, Any] | None,
    run_dir: str | None,
    frame: str | None,
    video: str | None,
    clip_start_sec: float | None,
    clip_end_sec: float | None,
    note: str | None,
) -> dict[str, Any]:
    base: dict[str, Any] = dict(existing or {})
    if run_dir is not None:
        base["run_dir"] = run_dir
    elif "run_dir" not in base:
        base["run_dir"] = ""
    if frame is not None:
        base["frame"] = frame
    elif "frame" not in base:
        base["frame"] = None
    if video is not None:
        base["video"] = video
    elif "video" not in base:
        base["video"] = None
    if clip_start_sec is not None:
        base["clip_start_sec"] = clip_start_sec
    elif "clip_start_sec" not in base:
        base["clip_start_sec"] = None
    if clip_end_sec is not None:
        base["clip_end_sec"] = clip_end_sec
    elif "clip_end_sec" not in base:
        base["clip_end_sec"] = None
    if note is not None:
        base["note"] = note
    elif "note" not in base:
        base["note"] = ""
    return base


def _normalize_annotations(raw_annotations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize defect highlight bounding boxes to clamped [0.0, 1.0] coordinates."""
    normalized: list[dict[str, Any]] = []
    for raw in raw_annotations:
        if not isinstance(raw, dict):
            continue
        try:
            x = float(raw.get("x", 0.0))
            y = float(raw.get("y", 0.0))
            w = float(raw.get("w", 0.0))
            h = float(raw.get("h", 0.0))
        except (TypeError, ValueError):
            continue
        x = max(0.0, min(0.99, x))
        y = max(0.0, min(0.99, y))
        w = max(0.01, min(1.0 - x, w))
        h = max(0.01, min(1.0 - y, h))
        side_raw = str(raw.get("side") or "both").strip().lower()
        side = side_raw if side_raw in VALID_ANNOTATION_SIDES else "both"
        src_raw = str(raw.get("source") or "audit").strip().lower()
        source = src_raw if src_raw in VALID_ANNOTATION_SOURCES else "audit"
        entry: dict[str, Any] = {
            "x": round(x, 4),
            "y": round(y, 4),
            "w": round(w, 4),
            "h": round(h, 4),
            "label": str(raw.get("label") or "").strip(),
            "side": side,
            "source": source,
        }
        note = str(raw.get("note") or "").strip()
        if note:
            entry["note"] = note
        normalized.append(entry)
    return normalized


def record_defect(
    map_path: str,
    path_id: str,
    defect_id: str,
    title: str | None = None,
    category: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    scene_screen: str | None = None,
    step_index: int | None = None,
    before_frame: str | None = None,
    before_video: str | None = None,
    before_start: float | None = None,
    before_end: float | None = None,
    before_run: str | None = None,
    before_note: str | None = None,
    after_frame: str | None = None,
    after_video: str | None = None,
    after_start: float | None = None,
    after_end: float | None = None,
    after_run: str | None = None,
    after_note: str | None = None,
    fix_summary: str | None = None,
    changed_files: list[str] | None = None,
    annotations: list[dict[str, Any]] | None = None,
    overwrite_before: bool = False,
) -> dict[str, Any]:
    """
    Record or update a defect with paired before/after evidence on an exploration path.

    On updates, existing `before` evidence is preserved unless `overwrite_before=True`.
    """
    if category is not None and category not in VALID_DEFECT_CATEGORIES:
        raise ValueError(f"Invalid category '{category}'; expected one of {VALID_DEFECT_CATEGORIES}")
    if severity is not None and severity not in VALID_DEFECT_SEVERITIES:
        raise ValueError(f"Invalid severity '{severity}'; expected one of {VALID_DEFECT_SEVERITIES}")
    if status is not None and status not in VALID_DEFECT_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_DEFECT_STATUSES}")

    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    if scene_screen and scene_screen.strip():
        _ensure_screen(data, scene_screen.strip())

    defects: list[dict[str, Any]] = path_entry.setdefault("defects", [])
    existing: dict[str, Any] | None = None
    for d in defects:
        if d.get("defect_id") == defect_id:
            existing = d
            break

    now = utc_now_iso()
    if existing is None:
        if not title or not title.strip():
            raise ValueError("--title is required when creating a new defect")
        before_obj = _build_evidence_dict(
            None, before_run, before_frame, before_video, before_start, before_end, before_note
        )
        has_after = any(
            v is not None for v in (after_frame, after_video, after_start, after_end, after_run, after_note)
        )
        after_obj = (
            _build_evidence_dict(
                None, after_run, after_frame, after_video, after_start, after_end, after_note
            )
            if has_after
            else None
        )
        defect_obj: dict[str, Any] = {
            "defect_id": defect_id,
            "path_id": path_id,
            "scene_screen": scene_screen.strip() if scene_screen else "",
            "step_index": step_index,
            "title": title.strip(),
            "category": category or "static",
            "severity": severity or "medium",
            "status": status or ("fixed" if has_after else "open"),
            "before": before_obj,
            "after": after_obj,
            "fix_summary": fix_summary or "",
            "changed_files": list(changed_files or []),
            "annotations": _normalize_annotations(annotations or []),
            "created_at": now,
            "updated_at": now,
        }
        defects.append(defect_obj)
    else:
        if title and title.strip():
            existing["title"] = title.strip()
        if category is not None:
            existing["category"] = category
        if severity is not None:
            existing["severity"] = severity
        if status is not None:
            existing["status"] = status
        if scene_screen is not None:
            existing["scene_screen"] = scene_screen.strip()
        if step_index is not None:
            existing["step_index"] = step_index
        has_before_update = any(
            v is not None for v in (before_frame, before_video, before_start, before_end, before_run, before_note)
        )
        if has_before_update and (overwrite_before or not existing.get("before")):
            existing["before"] = _build_evidence_dict(
                existing.get("before"),
                before_run,
                before_frame,
                before_video,
                before_start,
                before_end,
                before_note,
            )
        has_after_update = any(
            v is not None for v in (after_frame, after_video, after_start, after_end, after_run, after_note)
        )
        if has_after_update:
            existing["after"] = _build_evidence_dict(
                existing.get("after"),
                after_run,
                after_frame,
                after_video,
                after_start,
                after_end,
                after_note,
            )
        if fix_summary is not None:
            existing["fix_summary"] = fix_summary
        if changed_files is not None:
            existing["changed_files"] = list(changed_files)
        if annotations is not None:
            existing["annotations"] = _normalize_annotations(annotations)
        existing["updated_at"] = now
        defect_obj = existing

    save_map(map_path, data)
    return defect_obj


def summarize_map(map_path: str) -> dict[str, Any]:
    """Compute status and coverage summary for `exploration_map.json`."""
    data = load_map(map_path)
    paths: list[dict[str, Any]] = data.get("paths", [])
    screens: list[dict[str, Any]] = data.get("screens", [])

    paths_by_status: dict[str, int] = {k: 0 for k in VALID_PATH_STATUSES}
    defects_by_status: dict[str, int] = {k: 0 for k in VALID_DEFECT_STATUSES}
    defects_by_category: dict[str, int] = {k: 0 for k in VALID_DEFECT_CATEGORIES}

    total_defects = 0
    next_pending: str | None = None
    priority_rank = {"P0": 0, "P1": 1, "P2": 2}

    pending_candidates: list[tuple[int, int, str]] = []
    for idx, p in enumerate(paths):
        st = str(p.get("status", "pending"))
        paths_by_status[st] = paths_by_status.get(st, 0) + 1
        if st in ("pending", "in_progress"):
            prio = priority_rank.get(str(p.get("priority", "P1")), 1)
            pending_candidates.append((prio, idx, str(p["path_id"])))
        for d in p.get("defects", []):
            total_defects += 1
            dst = str(d.get("status", "open"))
            dcat = str(d.get("category", "static"))
            defects_by_status[dst] = defects_by_status.get(dst, 0) + 1
            defects_by_category[dcat] = defects_by_category.get(dcat, 0) + 1

    if pending_candidates:
        pending_candidates.sort()
        next_pending = pending_candidates[0][2]

    return {
        "session_id": data.get("session_id", ""),
        "app_name": data.get("app_name", ""),
        "platform": data.get("platform", ""),
        "screen_count": len(screens),
        "path_count": len(paths),
        "paths_by_status": paths_by_status,
        "defect_count": total_defects,
        "defects_by_status": defects_by_status,
        "defects_by_category": defects_by_category,
        "next_pending_path": next_pending,
    }


def _parse_json_list_arg(raw: str | None, flag_name: str = "--steps-json") -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return []
    if os.path.isfile(stripped):
        with open(stripped, "r", encoding="utf-8") as fh:
            parsed = json.load(fh)
    else:
        parsed = json.loads(stripped)
    if not isinstance(parsed, list):
        raise ValueError(f"{flag_name} must decode to a JSON array of objects")
    return parsed


def _parse_steps_arg(raw: str | None) -> list[dict[str, Any]] | None:
    return _parse_json_list_arg(raw, flag_name="--steps-json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage autonomous exploration paths and Before/After evidence for auto-refine."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize exploration_map.json.")
    p_init.add_argument("--map", required=True, help="Path to exploration_map.json.")
    p_init.add_argument("--session-id", required=True)
    p_init.add_argument("--app-name", required=True)
    p_init.add_argument("--platform", required=True)
    p_init.add_argument("--discovery-source", action="append", default=[])

    p_scr = sub.add_parser("upsert-screen", help="Create or update a screen node.")
    p_scr.add_argument("--map", required=True)
    p_scr.add_argument("--screen-id", required=True)
    p_scr.add_argument("--title", required=True)
    p_scr.add_argument("--description", default="")
    p_scr.add_argument("--accessibility-summary", default="")
    p_scr.add_argument("--sample-frame", default=None)

    p_path = sub.add_parser("upsert-path", help="Create or update an exploration path.")
    p_path.add_argument("--map", required=True)
    p_path.add_argument("--path-id", required=True)
    p_path.add_argument("--title", required=True)
    p_path.add_argument("--priority", default="P1", choices=list(VALID_PRIORITIES))
    p_path.add_argument("--status", default="pending", choices=list(VALID_PATH_STATUSES))
    p_path.add_argument("--entry-screen", default="")
    p_path.add_argument("--discovery-source", default="accessibility_tree")
    p_path.add_argument("--steps-json", default=None, help="JSON array string or path to JSON file.")

    p_st = sub.add_parser("set-path-status", help="Set exploration path status.")
    p_st.add_argument("--map", required=True)
    p_st.add_argument("--path-id", required=True)
    p_st.add_argument("--status", required=True, choices=list(VALID_PATH_STATUSES))

    p_base = sub.add_parser("record-baseline", help="Record whole-path before-campaign baseline.")
    p_base.add_argument("--map", required=True)
    p_base.add_argument("--path-id", required=True)
    p_base.add_argument("--overview-frame", required=True)
    p_base.add_argument("--run-dir", default="")
    p_base.add_argument("--case-id", default="")
    p_base.add_argument("--video", default=None)
    p_base.add_argument("--note", default="")
    p_base.add_argument("--force", action="store_true")

    p_fin = sub.add_parser("record-final", help="Record whole-path verified final snapshot.")
    p_fin.add_argument("--map", required=True)
    p_fin.add_argument("--path-id", required=True)
    p_fin.add_argument("--overview-frame", required=True)
    p_fin.add_argument("--run-dir", default="")
    p_fin.add_argument("--case-id", default="")
    p_fin.add_argument("--video", default=None)
    p_fin.add_argument("--note", default="")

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
    p_def.add_argument("--fix-summary", default=None)
    p_def.add_argument("--changed-files", default=None, help="Comma-separated file paths.")
    p_def.add_argument(
        "--annotations-json",
        default=None,
        help="JSON array string or path to JSON file of normalized defect highlight boxes.",
    )
    p_def.add_argument("--overwrite-before", action="store_true")

    p_sum = sub.add_parser("summary", help="Print JSON summary of exploration map.")
    p_sum.add_argument("--map", required=True)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "init":
        out = init_exploration_map(
            map_path=args.map,
            session_id=args.session_id,
            app_name=args.app_name,
            platform=args.platform,
            discovery_sources=args.discovery_source,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "upsert-screen":
        out = upsert_screen(
            map_path=args.map,
            screen_id=args.screen_id,
            title=args.title,
            description=args.description,
            accessibility_summary=args.accessibility_summary,
            sample_frame=args.sample_frame,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "upsert-path":
        out = upsert_path(
            map_path=args.map,
            path_id=args.path_id,
            title=args.title,
            priority=args.priority,
            status=args.status,
            entry_screen=args.entry_screen,
            discovery_source=args.discovery_source,
            steps=_parse_steps_arg(args.steps_json),
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "set-path-status":
        out = set_path_status(map_path=args.map, path_id=args.path_id, status=args.status)
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "record-baseline":
        out = record_baseline(
            map_path=args.map,
            path_id=args.path_id,
            overview_frame=args.overview_frame,
            run_dir=args.run_dir,
            case_id=args.case_id,
            video=args.video,
            note=args.note,
            force=args.force,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "record-final":
        out = record_final(
            map_path=args.map,
            path_id=args.path_id,
            overview_frame=args.overview_frame,
            run_dir=args.run_dir,
            case_id=args.case_id,
            video=args.video,
            note=args.note,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "record-defect":
        changed = (
            [c.strip() for c in args.changed_files.split(",") if c.strip()]
            if args.changed_files is not None
            else None
        )
        out = record_defect(
            map_path=args.map,
            path_id=args.path_id,
            defect_id=args.defect_id,
            title=args.title,
            category=args.category,
            severity=args.severity,
            status=args.status,
            scene_screen=args.scene_screen,
            step_index=args.step_index,
            before_frame=args.before_frame,
            before_video=args.before_video,
            before_start=args.before_start,
            before_end=args.before_end,
            before_run=args.before_run,
            before_note=args.before_note,
            after_frame=args.after_frame,
            after_video=args.after_video,
            after_start=args.after_start,
            after_end=args.after_end,
            after_run=args.after_run,
            after_note=args.after_note,
            fix_summary=args.fix_summary,
            changed_files=changed,
            annotations=_parse_json_list_arg(args.annotations_json, flag_name="--annotations-json"),
            overwrite_before=args.overwrite_before,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.command == "summary":
        print(json.dumps(summarize_map(args.map), indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
