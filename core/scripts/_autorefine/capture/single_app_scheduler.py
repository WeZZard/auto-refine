"""Probe JSONL parsing, window rounding, First-Fit Decreasing audit job packing, and path rebasing."""

from __future__ import annotations

import bisect
import json
import os
from typing import Any


def parse_probe_jsonl(log_text: str) -> dict[str, Any]:
    """Parse AutoRefineContinuityProbe JSONL events into closed windows and signals."""
    probe_init: dict[str, Any] | None = None
    windows: list[dict[str, Any]] = []
    signal_changes: list[dict[str, Any]] = []
    for raw in log_text.splitlines():
        s = raw.strip()
        if not s:
            continue
        ev = json.loads(s)
        ev_type = ev.get("type")
        if ev_type == "probe_init":
            probe_init = ev
        elif ev_type == "window_end":
            windows.append(ev)
        elif ev_type == "signal_change":
            signal_changes.append(ev)
    return {"probe_init": probe_init, "windows": windows, "signal_changes": signal_changes}


def is_micro_update_only_window(
    w: dict[str, Any],
    window_signals: list[dict[str, Any]],
    min_update_window_sec: float = 0.02,
) -> bool:
    """Return True only for spurious 1-tick `update`-only micro-windows."""
    reasons = [str(r) for r in (w.get("reasons") or [])]
    if reasons != ["update"]:
        return False
    if int(w.get("max_touches", 0)) != 0 or int(w.get("max_gestures", 0)) != 0 or int(w.get("max_scrolls", 0)) != 0:
        return False

    wid = w.get("window_id")
    matching_signals = [
        sc
        for sc in window_signals
        if ("window_id" not in sc) or (wid is not None and int(sc.get("window_id", -1)) == int(wid))
    ]
    if matching_signals:
        return False

    start_media = float(w.get("start_media_time", 0.0))
    end_media = float(w.get("end_media_time", start_media))
    return max(0.0, end_media - start_media) < (float(min_update_window_sec) - 1e-9)


def deduplicate_static_hold_frames(frames_meta: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse contiguous runs of `>= 3` identical `coded_index` frames to first/last boundaries."""
    if not frames_meta:
        return []

    runs: list[list[dict[str, Any]]] = []
    for entry in frames_meta:
        coded_idx = entry.get("coded_index")
        if (
            runs
            and coded_idx is not None
            and runs[-1][0].get("coded_index") is not None
            and runs[-1][0].get("coded_index") == coded_idx
        ):
            runs[-1].append(entry)
        else:
            runs.append([entry])

    deduped: list[dict[str, Any]] = []
    for run in runs:
        run_len = len(run)
        if run_len >= 3:
            first = dict(run[0])
            first["hold_frame_count"] = run_len
            first["collapsed_hold_frames"] = run_len - 2
            deduped.append(first)
            deduped.append(dict(run[-1]))
        else:
            for item in run:
                deduped.append(dict(item))
    return deduped


def round_window_to_frame_indices(
    frame_table: list[dict[str, Any]],
    target_start_pts: float,
    target_end_pts: float,
    close_pts: float | None = None,
) -> tuple[int, int]:
    """Round continuous `[target_start_pts, target_end_pts]` onto real coded frame indices."""
    if not frame_table:
        raise ValueError("Cannot round window onto empty frame_table")

    n = len(frame_table)
    pts_list = [float(row["pts_sec"]) for row in frame_table]
    i = max(0, min(n - 1, bisect.bisect_right(pts_list, target_start_pts) - 1))
    j = bisect.bisect_left(pts_list, target_end_pts)
    if j >= n:
        j = n - 1
    elif close_pts is not None and j > i and pts_list[j] > close_pts:
        j = j - 1
    if j < i:
        j = i
    return (i, j)


def split_extreme_window(
    start_idx: int,
    end_idx: int,
    hard_max_frames: int = 120,
    overlap_frames: int = 2,
) -> list[tuple[int, int]]:
    """Keep normal animations unbroken; split only extreme windows with seam overlap."""
    total = end_idx - start_idx + 1
    if total <= hard_max_frames or hard_max_frames <= overlap_frames:
        return [(start_idx, end_idx)]

    step = hard_max_frames - overlap_frames
    segments: list[tuple[int, int]] = []
    cur = start_idx
    while cur <= end_idx:
        seg_end = min(end_idx, cur + hard_max_frames - 1)
        segments.append((cur, seg_end))
        if seg_end == end_idx:
            break
        cur += step
    return segments


def schedule_audit_jobs(
    items: list[dict[str, Any]],
    target_frames_per_job: int = 80,
    max_cases_per_job: int = 10,
    heavy_window_frames: int = 40,
) -> list[dict[str, Any]]:
    """Pack audit items into balanced jobs using workload-aware First-Fit Decreasing."""
    jobs: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {"continuity_check": [], "visual_check": []}
    for item in items:
        grouped.setdefault(str(item.get("check_type", "visual_check")), []).append(item)

    def _emit_job(check_type: str, batch_items: list[dict[str, Any]], dedicated: bool) -> dict[str, Any]:
        return {
            "job_index": len(jobs) + 1,
            "job_id": f"job_{len(jobs) + 1:03d}_{check_type}",
            "check_type": check_type,
            "dedicated_heavy_window": dedicated,
            "total_frames": sum(int(it["frame_count"]) for it in batch_items),
            "case_ids": sorted({str(it["case_id"]) for it in batch_items}),
            "items": batch_items,
        }

    for check_type in ("continuity_check", "visual_check"):
        bucket = grouped.get(check_type, [])
        heavy = [it for it in bucket if int(it["frame_count"]) >= heavy_window_frames]
        light = [it for it in bucket if int(it["frame_count"]) < heavy_window_frames]

        for h_item in heavy:
            jobs.append(_emit_job(check_type, [h_item], dedicated=True))

        light_sorted = sorted(light, key=lambda x: (-int(x["frame_count"]), str(x["case_id"])))
        bins: list[dict[str, Any]] = []
        for item in light_sorted:
            f_cnt = int(item["frame_count"])
            c_id = str(item["case_id"])
            placed = False
            for b in bins:
                new_cases = b["cases"] | {c_id}
                if (b["frames"] + f_cnt <= target_frames_per_job) and (len(new_cases) <= max_cases_per_job):
                    b["items"].append(item)
                    b["frames"] += f_cnt
                    b["cases"] = new_cases
                    placed = True
                    break
            if not placed:
                bins.append({"items": [item], "frames": f_cnt, "cases": {c_id}})

        for b in bins:
            jobs.append(_emit_job(check_type, b["items"], dedicated=False))

    return jobs


def _resolve_portable_frame_rel_path(frame: dict[str, Any], old_run_dir: str) -> str:
    raw_rel = frame.get("rel_path")
    if isinstance(raw_rel, str) and raw_rel.strip():
        candidate = raw_rel.strip().replace("\\", "/")
    else:
        raw_path = str(frame.get("path") or "").strip().replace("\\", "/")
        if not raw_path:
            raise ValueError("Frame entry is missing both 'rel_path' and 'path'.")
        old_prefix = old_run_dir.strip().replace("\\", "/").rstrip("/")
        if old_prefix and raw_path.startswith(old_prefix + "/"):
            candidate = raw_path[len(old_prefix) + 1 :]
        elif "/slices/" in raw_path:
            candidate = "slices/" + raw_path.split("/slices/", 1)[1]
        elif raw_path.startswith("slices/"):
            candidate = raw_path
        elif not raw_path.startswith("/"):
            candidate = raw_path
        else:
            raise ValueError(f"Cannot derive relative path inside run_dir from {raw_path!r}")

    if candidate.startswith("/") or ":" in candidate.split("/", 1)[0]:
        raise ValueError(f"Unsafe absolute relative frame path: {candidate!r}")
    parts = [p for p in candidate.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"Unsafe traversal in frame path: {candidate!r}")
    return "/".join(parts)


def rebase_audit_plan(run_dir: str) -> dict[str, Any]:
    """Rewrite guest absolute paths inside `audit_plan.json` onto `run_dir` without ffmpeg or queueing."""
    new_run_abs = os.path.abspath(os.path.expanduser(run_dir))
    real_run_abs = os.path.realpath(new_run_abs)
    plan_path = os.path.join(new_run_abs, "audit_plan.json")
    if not os.path.isfile(plan_path):
        raise FileNotFoundError(f"Missing audit_plan.json: {plan_path}")

    with open(plan_path, "r", encoding="utf-8") as fh:
        plan = json.load(fh)
    if not isinstance(plan, dict):
        raise ValueError(f"Invalid audit_plan.json payload in {plan_path}")

    old_run_dir = str(plan.get("run_dir") or "")
    plan["run_dir"] = new_run_abs
    rebased_frames = 0

    def _rebase_frame_list(frames: Any) -> None:
        nonlocal rebased_frames
        if not isinstance(frames, list):
            return
        for frame in frames:
            if not isinstance(frame, dict):
                continue
            rel_norm = _resolve_portable_frame_rel_path(frame, old_run_dir)
            new_path = os.path.abspath(os.path.join(new_run_abs, rel_norm))
            real_new_path = os.path.realpath(new_path)
            if os.path.commonpath([real_run_abs, real_new_path]) != real_run_abs:
                raise ValueError(f"Rebased frame path escapes run_dir: {rel_norm!r}")
            if not os.path.isfile(new_path):
                raise FileNotFoundError(f"Missing rebased slice PNG: {new_path}")
            frame["rel_path"] = rel_norm
            frame["path"] = new_path
            rebased_frames += 1

    jobs = plan.get("jobs") or []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        _rebase_frame_list(job.get("frames"))
        for item in job.get("items") or []:
            if isinstance(item, dict):
                _rebase_frame_list(item.get("frames"))

    tmp_path = f"{plan_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, plan_path)

    return {
        "audit_plan_path": plan_path,
        "run_dir": new_run_abs,
        "rebased_frames": rebased_frames,
        "job_count": len(jobs),
    }
