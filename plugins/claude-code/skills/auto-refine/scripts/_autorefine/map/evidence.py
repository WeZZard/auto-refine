"""Baseline/final entrance snapshots, defects, rounds, and map summary statistics."""

from __future__ import annotations

import os
import re
from typing import Any

from _autorefine.common import utc_now_iso, validate_image_reference
from _autorefine.map.schema import (
    VALID_DEFECT_CATEGORIES,
    VALID_DEFECT_SEVERITIES,
    VALID_DEFECT_STATUSES,
    find_path,
    load_map,
    normalize_and_validate_what_changed,
    normalize_annotations,
    normalize_round_status,
    path_traversed_screens,
    save_map,
    validate_defect_status_transition,
    validate_human_defect_text,
    validate_screen_id,
)


def _infer_round_index(round_id: str, existing_rounds: list[dict[str, Any]]) -> int:
    m = re.search(r"([1-9][0-9]*)$", round_id.strip())
    if m:
        return int(m.group(1))
    m_any = re.search(r"0*([1-9][0-9]*)", round_id.strip())
    if m_any:
        return int(m_any.group(1))
    return max((int(r.get("round_index") or 0) for r in existing_rounds if isinstance(r, dict)), default=0) + 1


def upsert_round_in_data(
    data: dict[str, Any],
    round_id: str,
    *,
    round_index: int | None = None,
    wave: int | None = None,
    path_id: str | None = None,
    path_ids: list[str] | None = None,
    status: str | None = None,
    duration_sec: float | None = None,
    run_dir: str | None = None,
    defect_ids: list[str] | None = None,
    notes: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    rid = str(round_id or "").strip()
    if not rid:
        raise ValueError("round_id must be a non-empty string.")
    if wave is not None and (not isinstance(wave, int) or wave <= 0):
        raise ValueError(f"wave must be a positive integer (got {wave!r}).")

    known_paths = {
        str(p.get("path_id") or "") for p in (data.get("paths") or []) if isinstance(p, dict) and p.get("path_id")
    }
    explicit_primary = path_id.strip() if (path_id is not None and path_id.strip()) else ""
    incoming_pids = list(dict.fromkeys(str(pid or "").strip() for pid in (path_ids or []) if str(pid or "").strip()))
    if explicit_primary and explicit_primary not in incoming_pids:
        incoming_pids.append(explicit_primary)
    for pid in incoming_pids:
        if pid not in known_paths:
            raise KeyError(f"Exploration path not found for round '{rid}': {pid}")

    rounds: list[dict[str, Any]] = data.setdefault("rounds", [])
    existing = next((item for item in rounds if isinstance(item, dict) and item.get("round_id") == rid), None)
    now = recorded_at.strip() if (isinstance(recorded_at, str) and recorded_at.strip()) else utc_now_iso()

    if existing is None:
        resolved_index = (
            int(round_index)
            if (round_index is not None and int(round_index) > 0)
            else _infer_round_index(rid, rounds)
        )
        created: dict[str, Any] = {
            "round_id": rid,
            "round_index": resolved_index,
            "wave": wave,
            "path_id": explicit_primary or (incoming_pids[0] if incoming_pids else ""),
            "path_ids": list(incoming_pids),
            "status": normalize_round_status(status, default="passed"),
            "duration_sec": float(duration_sec) if duration_sec is not None else None,
            "run_dir": str(run_dir or "").strip(),
            "defect_ids": [str(d).strip() for d in (defect_ids or []) if str(d).strip()],
            "notes": str(notes or "").strip(),
            "recorded_at": now,
        }
        rounds.append(created)
        return created

    if round_index is not None and int(round_index) > 0:
        existing["round_index"] = int(round_index)
    elif not existing.get("round_index"):
        existing["round_index"] = _infer_round_index(rid, rounds)
    if wave is not None:
        existing["wave"] = wave
    if incoming_pids:
        merged_pids = list(existing.get("path_ids") or [])
        if existing.get("path_id") and existing["path_id"] not in merged_pids:
            merged_pids.insert(0, str(existing["path_id"]))
        for pid in incoming_pids:
            if pid not in merged_pids:
                merged_pids.append(pid)
        existing["path_ids"] = merged_pids
        if explicit_primary:
            existing["path_id"] = explicit_primary
        elif not existing.get("path_id"):
            existing["path_id"] = merged_pids[0]
    if status is not None:
        existing["status"] = normalize_round_status(status)
    if duration_sec is not None:
        existing["duration_sec"] = float(duration_sec)
    if run_dir is not None and run_dir.strip():
        existing["run_dir"] = run_dir.strip()
    if defect_ids is not None:
        merged_dids = list(existing.get("defect_ids") or [])
        for did in defect_ids:
            cleaned_did = str(did or "").strip()
            if cleaned_did and cleaned_did not in merged_dids:
                merged_dids.append(cleaned_did)
        existing["defect_ids"] = merged_dids
    if notes is not None and notes.strip():
        existing["notes"] = notes.strip()
    if recorded_at is not None and recorded_at.strip():
        existing["recorded_at"] = recorded_at.strip()
    elif not existing.get("recorded_at"):
        existing["recorded_at"] = now
    return existing


def upsert_round(
    map_path: str,
    round_id: str,
    round_index: int | None = None,
    wave: int | None = None,
    path_id: str | None = None,
    path_ids: list[str] | None = None,
    status: str | None = None,
    duration_sec: float | None = None,
    run_dir: str | None = None,
    defect_ids: list[str] | None = None,
    notes: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Create or update a refinement round entry inside `exploration_map.json`."""
    data = load_map(map_path)
    entry = upsert_round_in_data(
        data,
        round_id,
        round_index=round_index,
        wave=wave,
        path_id=path_id,
        path_ids=path_ids,
        status=status,
        duration_sec=duration_sec,
        run_dir=run_dir,
        defect_ids=defect_ids,
        notes=notes,
        recorded_at=recorded_at,
    )
    save_map(map_path, data)
    return entry


def record_baseline(
    map_path: str,
    path_id: str,
    overview_frame: str,
    run_dir: str = "",
    case_id: str = "",
    video: str | None = None,
    note: str = "",
    force: bool = False,
    round_id: str | None = None,
    source_frame: str | None = None,
    source_note: str = "",
) -> dict[str, Any]:
    """
    Record the initial entrance overview baseline snapshot, preserving both the
    initial app baseline and initial `source_reference` as one atomic evidence set
    unless `force=True`.
    """
    data = load_map(map_path)
    path_entry = find_path(data, path_id)
    now = utc_now_iso()
    anchor_dir = os.path.dirname(os.path.abspath(map_path))

    if source_frame:
        validate_image_reference(source_frame, anchor_dir=anchor_dir, field_name="source_frame")

    if path_entry.get("baseline") is not None and not force:
        if source_frame and path_entry.get("source_reference") is None:
            path_entry["source_reference"] = {
                "overview_frame": source_frame,
                "note": source_note,
                "recorded_at": now,
            }
            save_map(map_path, data)
        return {"preserved": True, "path_id": path_id, "baseline": path_entry["baseline"]}

    if source_frame:
        path_entry["source_reference"] = {
            "overview_frame": source_frame,
            "note": source_note,
            "recorded_at": now,
        }

    cleaned_round = str(round_id).strip() if round_id and str(round_id).strip() else None
    snapshot: dict[str, Any] = {
        "run_dir": run_dir,
        "case_id": case_id,
        "overview_frame": overview_frame,
        "video": video,
        "note": note,
        "recorded_at": now,
    }
    if cleaned_round:
        snapshot["round_id"] = cleaned_round
        upsert_round_in_data(data, cleaned_round, path_id=path_id, run_dir=run_dir or None, recorded_at=now)
    path_entry["baseline"] = snapshot
    save_map(map_path, data)
    return {"preserved": False, "path_id": path_id, "baseline": snapshot}


def record_final(
    map_path: str,
    path_id: str,
    overview_frame: str,
    run_dir: str = "",
    case_id: str = "",
    video: str | None = None,
    note: str = "",
    round_id: str | None = None,
) -> dict[str, Any]:
    """Record or refresh the final verified entrance overview snapshot."""
    data = load_map(map_path)
    path_entry = find_path(data, path_id)
    now = utc_now_iso()
    cleaned_round = str(round_id).strip() if round_id and str(round_id).strip() else None
    snapshot: dict[str, Any] = {
        "run_dir": run_dir,
        "case_id": case_id,
        "overview_frame": overview_frame,
        "video": video,
        "note": note,
        "recorded_at": now,
    }
    if cleaned_round:
        snapshot["round_id"] = cleaned_round
        upsert_round_in_data(data, cleaned_round, path_id=path_id, run_dir=run_dir or None, recorded_at=now)
    path_entry["final"] = snapshot
    save_map(map_path, data)
    return {"path_id": path_id, "final": snapshot}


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
    base["run_dir"] = run_dir if run_dir is not None else base.get("run_dir", "")
    base["frame"] = frame if frame is not None else base.get("frame")
    base["video"] = video if video is not None else base.get("video")
    base["clip_start_sec"] = clip_start_sec if clip_start_sec is not None else base.get("clip_start_sec")
    base["clip_end_sec"] = clip_end_sec if clip_end_sec is not None else base.get("clip_end_sec")
    base["note"] = note if note is not None else base.get("note", "")
    return base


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
    what_changed: list[str] | None = None,
    fix_summary: str | None = None,
    changed_files: list[str] | None = None,
    annotations: list[dict[str, Any]] | None = None,
    overwrite_before: bool = False,
    round_id: str | None = None,
    wave: int | None = None,
    source_frame: str | None = None,
    source_note: str | None = None,
) -> dict[str, Any]:
    """Record or update a defect with paired before/after evidence on an exploration path."""
    if category is not None and category not in VALID_DEFECT_CATEGORIES:
        raise ValueError(f"Invalid category '{category}'; expected one of {VALID_DEFECT_CATEGORIES}")
    if severity is not None and severity not in VALID_DEFECT_SEVERITIES:
        raise ValueError(f"Invalid severity '{severity}'; expected one of {VALID_DEFECT_SEVERITIES}")
    if status is not None and status not in VALID_DEFECT_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_DEFECT_STATUSES}")
    for lbl, val in (("title", title), ("before_note", before_note), ("after_note", after_note)):
        if val is not None and val.strip():
            validate_human_defect_text(val, lbl)
    cleaned_wc = normalize_and_validate_what_changed(what_changed) if what_changed is not None else None

    data = load_map(map_path)
    path_entry = find_path(data, path_id)
    registered_screens = {str(s.get("screen_id") or "") for s in (data.get("screens") or []) if isinstance(s, dict)}
    path_screens = path_traversed_screens(path_entry)
    steps_count = len(path_entry.get("steps") or [])

    resolved_scene: str | None = None
    if scene_screen is not None:
        raw_scene = scene_screen.strip()
        if raw_scene:
            sid = validate_screen_id(raw_scene, "scene_screen")
            if sid not in registered_screens:
                raise ValueError(
                    f"Unknown scene_screen '{sid}'; register canonical screens via upsert-path/upsert-screen."
                )
            if sid not in path_screens:
                raise ValueError(f"scene_screen '{sid}' is not traversed by path '{path_id}' ({sorted(path_screens)}).")
            resolved_scene = sid
        else:
            resolved_scene = ""

    if step_index is not None and (step_index < 1 or step_index > steps_count):
        raise ValueError(f"step_index={step_index} is out of range for path '{path_id}' (expected 1..{steps_count}).")

    anchor_dir = os.path.dirname(os.path.abspath(map_path))
    if source_frame:
        validate_image_reference(source_frame, anchor_dir=anchor_dir, field_name="source_frame")

    defects: list[dict[str, Any]] = path_entry.setdefault("defects", [])
    existing = next((d for d in defects if d.get("defect_id") == defect_id), None)
    now = utc_now_iso()
    cleaned_round = str(round_id).strip() if (round_id is not None and str(round_id).strip()) else None
    if wave is not None and (not isinstance(wave, int) or wave <= 0):
        raise ValueError(f"wave must be a positive integer (got {wave!r}).")
    prior_context: dict[str, str] | None = None

    if existing is None:
        if not title or not title.strip():
            raise ValueError("--title is required when creating a new defect")
        before_obj = _build_evidence_dict(
            None, before_run, before_frame, before_video, before_start, before_end, before_note
        )
        has_after = any(v is not None for v in (after_frame, after_video, after_start, after_end, after_run, after_note))
        after_obj = (
            _build_evidence_dict(None, after_run, after_frame, after_video, after_start, after_end, after_note)
            if has_after
            else None
        )
        defect_obj: dict[str, Any] = {
            "defect_id": defect_id,
            "path_id": path_id,
            "scene_screen": resolved_scene or "",
            "step_index": step_index,
            "title": title.strip(),
            "category": category or "static",
            "severity": severity or "medium",
            "status": status or "open",
            "before": before_obj,
            "after": after_obj,
            "what_changed": list(cleaned_wc or []),
            "fix_summary": fix_summary or "",
            "changed_files": list(changed_files or []),
            "annotations": normalize_annotations(annotations or []),
            "created_at": now,
            "updated_at": now,
        }
        if cleaned_round is not None:
            defect_obj["round_id"] = cleaned_round
        if wave is not None:
            defect_obj["wave"] = wave
        if source_frame:
            defect_obj["source_reference"] = {"frame": source_frame, "note": source_note or ""}
        defects.append(defect_obj)
    else:
        prev_title = str(existing.get("title") or "")
        prev_before_note = str((existing.get("before") or {}).get("note") or "")
        if title and title.strip():
            existing["title"] = title.strip()
        for key, val in (
            ("category", category),
            ("severity", severity),
            ("status", status),
            ("scene_screen", resolved_scene),
            ("step_index", step_index),
            ("round_id", cleaned_round),
            ("wave", wave),
        ):
            if val is not None:
                existing[key] = val
        if any(v is not None for v in (before_frame, before_video, before_start, before_end, before_run, before_note)):
            if overwrite_before or not existing.get("before"):
                existing["before"] = _build_evidence_dict(
                    existing.get("before"), before_run, before_frame, before_video, before_start, before_end, before_note
                )
        if any(v is not None for v in (after_frame, after_video, after_start, after_end, after_run, after_note)):
            existing["after"] = _build_evidence_dict(
                existing.get("after"), after_run, after_frame, after_video, after_start, after_end, after_note
            )
        if cleaned_wc is not None:
            existing["what_changed"] = list(cleaned_wc)
        else:
            existing.setdefault("what_changed", [])
        if fix_summary is not None:
            existing["fix_summary"] = fix_summary
        if changed_files is not None:
            existing["changed_files"] = list(changed_files)
        if annotations is not None:
            existing["annotations"] = normalize_annotations(annotations)
        if source_frame is not None:
            existing["source_reference"] = {"frame": source_frame, "note": source_note or ""}
        existing["updated_at"] = now
        defect_obj = existing
        if defect_obj.get("status") == "fixed":
            prior_context = {"title": prev_title, "before_note": prev_before_note}

    validate_defect_status_transition(defect_obj)
    eff_round = str(defect_obj.get("round_id") or "").strip()
    if eff_round:
        upsert_round_in_data(
            data,
            eff_round,
            wave=defect_obj.get("wave") if isinstance(defect_obj.get("wave"), int) else None,
            path_id=path_id,
            run_dir=(after_run or before_run) or None,
            defect_ids=[defect_id],
            recorded_at=now,
        )

    save_map(map_path, data)
    return {**defect_obj, "prior_context": prior_context} if prior_context is not None else defect_obj
