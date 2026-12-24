"""Decoded video frame table, probe-bounded audit scheduling, and fixed-FPS PNG slicing (Layer 1)."""

from __future__ import annotations

import bisect
import json
import math
import os
import shutil
import subprocess
from typing import Any

from _autorefine.common import link_or_copy_file, load_json, save_json


def _validate_fps(fps: float) -> float:
    rate = float(fps)
    if not math.isfinite(rate) or rate <= 0.0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    return rate


def _reset_dir(path: str) -> None:
    if os.path.exists(path):
        shutil.rmtree(path)
    os.makedirs(path, exist_ok=True)


def _run_ffmpeg_select(video_path: str, out_dir: str, prefix: str, select_expr: str, start_number: int, expected_count: int, err_label: str) -> list[str]:
    _reset_dir(out_dir)
    subprocess.check_call([
        "ffmpeg", "-y", "-v", "error", "-i", video_path, "-vf", f"select='{select_expr}',setpts=N",
        "-fps_mode", "passthrough", "-start_number", str(start_number), os.path.join(out_dir, f"{prefix}%05d.png"),
    ])
    extracted = sorted(f for f in os.listdir(out_dir) if f.startswith(prefix) and f.endswith(".png"))
    if len(extracted) != expected_count:
        raise RuntimeError(f"{err_label} for {video_path}: expected {expected_count}, got {len(extracted)}")
    return [os.path.join(out_dir, fn) for fn in extracted]


def read_decoded_frame_table(video_path: str) -> list[dict[str, Any]]:
    """Read ordered 1-to-1 decoded frame metadata (`index`, `pts_sec`, `pict_type`) via ffprobe."""
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts_time,pict_type", "-of", "csv=p=0", video_path],
        text=True,
    )
    table: list[dict[str, Any]] = []
    for line in out.splitlines():
        if not (raw := line.strip()):
            continue
        parts = [p.strip() for p in raw.split(",")]
        pts_tok = parts[0] if parts else ""
        if pts_tok and pts_tok.upper() != "N/A":
            table.append({"index": len(table), "pts_sec": float(pts_tok), "pict_type": parts[1] if len(parts) > 1 and parts[1] else "?"})
    return table


def map_time_to_frame_index(time_sec: float, fps: float) -> int:
    """Map continuous video time `time_sec >= 0` onto the 0-based fixed-FPS grid index."""
    return max(0, int(math.floor(max(0.0, float(time_sec)) * _validate_fps(fps) + 1e-6)))


def lookup_coded_index_at_grid_frame(pts_list: list[float], frame_index: int, fps: float) -> int:
    """Return the latest decoded frame index active at 0-based grid slot `frame_index`."""
    if not pts_list:
        raise ValueError("Cannot lookup coded index in empty pts_list")
    idx = bisect.bisect_right(pts_list, max(0, int(frame_index)) / _validate_fps(fps) + 1e-6) - 1
    return max(0, min(len(pts_list) - 1, idx))


def plan_fixed_fps_window_frames(frame_table: list[dict[str, Any]], start_frame_idx: int, end_frame_idx: int, fps: float) -> list[dict[str, Any]]:
    """Plan 0-based fixed-FPS grid slots `[start_frame_idx .. end_frame_idx]` mapped to coded frames."""
    if not frame_table:
        raise ValueError("Cannot plan frames on empty frame_table")
    rate = _validate_fps(fps)
    if end_frame_idx < start_frame_idx:
        raise ValueError(f"end_frame_idx ({end_frame_idx}) must be >= start_frame_idx ({start_frame_idx})")
    start_n = max(0, int(start_frame_idx))
    end_n = max(start_n, int(end_frame_idx))
    pts_list, seen_coded, planned = [float(r["pts_sec"]) for r in frame_table], set(), []
    for n in range(start_n, end_n + 1):
        cidx = lookup_coded_index_at_grid_frame(pts_list, n, rate)
        is_hold = cidx in seen_coded
        seen_coded.add(cidx)
        row = frame_table[cidx]
        planned.append({
            "frame_index": n, "filename": f"frame_{n:05d}.png", "coded_index": cidx,
            "pts_sec": round(n / rate, 6), "coded_pts_sec": round(float(row["pts_sec"]), 6),
            "pict_type": str(row["pict_type"]), "is_hold_frame": is_hold,
        })
    return planned


def extract_frame_slice(video_path: str, out_dir: str, start_idx: int, end_idx: int) -> list[str]:
    """Extract exact coded frames `[start_idx .. end_idx]` (0-based inclusive) 1-to-1."""
    if end_idx < start_idx:
        raise ValueError(f"end_idx ({end_idx}) must be >= start_idx ({start_idx})")
    return _run_ffmpeg_select(
        video_path, out_dir, "frame_", f"between(n\\,{start_idx}\\,{end_idx})",
        start_idx + 1, end_idx - start_idx + 1, f"Slice extraction count mismatch for [{start_idx}..{end_idx}]",
    )


def extract_fixed_fps_window_slice(video_path: str, out_dir: str, frame_table: list[dict[str, Any]], start_frame_idx: int, end_frame_idx: int, fps: float) -> list[dict[str, Any]]:
    """Extract unique coded frames for 0-based fixed-FPS grid slots into `out_dir/frame_<n:05d>.png`."""
    planned = plan_fixed_fps_window_frames(frame_table, start_frame_idx, end_frame_idx, fps)
    _reset_dir(out_dir)
    coded_indices = [int(e["coded_index"]) for e in planned]
    min_coded, max_coded = min(coded_indices), max(coded_indices)
    coded_dir = os.path.join(out_dir, "_coded")
    coded_by_idx = {min_coded + i: p for i, p in enumerate(extract_frame_slice(video_path, coded_dir, min_coded, max_coded))}
    placed: dict[int, str] = {}
    frames_meta: list[dict[str, Any]] = []
    for entry in planned:
        cidx, dst_path = int(entry["coded_index"]), os.path.join(out_dir, str(entry["filename"]))
        if cidx not in placed:
            os.replace(coded_by_idx[cidx], dst_path)
            placed[cidx] = dst_path
        else:
            link_or_copy_file(placed[cidx], dst_path)
        frames_meta.append({"path": dst_path, **entry})
    shutil.rmtree(coded_dir, ignore_errors=True)
    return frames_meta


def extract_coded_frame_set(video_path: str, out_dir: str, coded_indices: list[int] | set[int]) -> dict[int, str]:
    """Decode an arbitrary set of 0-based coded frame indices in a single `ffmpeg` pass."""
    if not (sorted_idx := sorted({int(idx) for idx in coded_indices if int(idx) >= 0})):
        return {}
    runs: list[tuple[int, int]] = []
    run_start = run_prev = sorted_idx[0]
    for idx in sorted_idx[1:]:
        if idx == run_prev + 1:
            run_prev = idx
        else:
            runs.append((run_start, run_prev))
            run_start = run_prev = idx
    runs.append((run_start, run_prev))
    select_expr = "+".join(f"eq(n\\,{a})" if a == b else f"between(n\\,{a}\\,{b})" for a, b in runs)
    return dict(zip(sorted_idx, _run_ffmpeg_select(video_path, out_dir, "pool_", select_expr, 1, len(sorted_idx), "Coded frame pool count mismatch")))


def parse_probe_jsonl(log_text: str) -> dict[str, Any]:
    """Parse AutoRefineContinuityProbe JSONL events into closed windows and signals."""
    probe_init, windows, signal_changes = None, [], []
    for raw in log_text.splitlines():
        if not (s := raw.strip()):
            continue
        ev = json.loads(s)
        if ev.get("type") == "probe_init":
            probe_init = ev
        elif ev.get("type") == "window_end":
            windows.append(ev)
        elif ev.get("type") == "signal_change":
            signal_changes.append(ev)
    return {"probe_init": probe_init, "windows": windows, "signal_changes": signal_changes}


def is_micro_update_only_window(w: dict[str, Any], window_signals: list[dict[str, Any]], min_update_window_sec: float = 0.02) -> bool:
    """Return True only for spurious 1-tick `update`-only micro-windows."""
    if [str(r) for r in (w.get("reasons") or [])] != ["update"]:
        return False
    if any(int(w.get(k, 0)) != 0 for k in ("max_touches", "max_gestures", "max_scrolls")):
        return False
    wid = w.get("window_id")
    if any(("window_id" not in sc) or (wid is not None and int(sc.get("window_id", -1)) == int(wid)) for sc in window_signals):
        return False
    start_media = float(w.get("start_media_time", 0.0))
    return max(0.0, float(w.get("end_media_time", start_media)) - start_media) < (float(min_update_window_sec) - 1e-9)


def deduplicate_static_hold_frames(frames_meta: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse contiguous runs of `>= 3` identical `coded_index` frames to first/last boundaries."""
    runs: list[list[dict[str, Any]]] = []
    for entry in frames_meta:
        cidx = entry.get("coded_index")
        if runs and cidx is not None and runs[-1][0].get("coded_index") == cidx:
            runs[-1].append(entry)
        else:
            runs.append([entry])
    deduped: list[dict[str, Any]] = []
    for run in runs:
        if len(run) >= 3:
            deduped.extend(({**run[0], "hold_frame_count": len(run), "collapsed_hold_frames": len(run) - 2}, dict(run[-1])))
        else:
            deduped.extend(dict(item) for item in run)
    return deduped


def round_window_to_frame_indices(frame_table: list[dict[str, Any]], target_start_pts: float, target_end_pts: float, close_pts: float | None = None) -> tuple[int, int]:
    """Round continuous `[target_start_pts, target_end_pts]` onto real coded frame indices."""
    if not frame_table:
        raise ValueError("Cannot round window onto empty frame_table")
    n, pts_list = len(frame_table), [float(row["pts_sec"]) for row in frame_table]
    i = max(0, min(n - 1, bisect.bisect_right(pts_list, target_start_pts) - 1))
    j = bisect.bisect_left(pts_list, target_end_pts)
    if j >= n:
        j = n - 1
    elif close_pts is not None and j > i and pts_list[j] > close_pts:
        j -= 1
    return (i, max(i, j))


def split_extreme_window(start_idx: int, end_idx: int, hard_max_frames: int = 120, overlap_frames: int = 2) -> list[tuple[int, int]]:
    """Keep normal animations unbroken; split only extreme windows with seam overlap."""
    if end_idx - start_idx + 1 <= hard_max_frames or hard_max_frames <= overlap_frames:
        return [(start_idx, end_idx)]
    step, segments, cur = hard_max_frames - overlap_frames, [], start_idx
    while cur <= end_idx:
        seg_end = min(end_idx, cur + hard_max_frames - 1)
        segments.append((cur, seg_end))
        if seg_end == end_idx:
            break
        cur += step
    return segments


def schedule_audit_jobs(items: list[dict[str, Any]], target_frames_per_job: int = 80, max_cases_per_job: int = 10, heavy_window_frames: int = 40) -> list[dict[str, Any]]:
    """Pack audit items into balanced jobs using workload-aware First-Fit Decreasing."""
    jobs: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {"continuity_check": [], "visual_check": []}
    for item in items:
        grouped.setdefault(str(item.get("check_type", "visual_check")), []).append(item)

    def _emit_job(check_type: str, batch_items: list[dict[str, Any]], dedicated: bool) -> None:
        idx = len(jobs) + 1
        jobs.append({
            "job_index": idx, "job_id": f"job_{idx:03d}_{check_type}", "check_type": check_type,
            "dedicated_heavy_window": dedicated, "total_frames": sum(int(it["frame_count"]) for it in batch_items),
            "case_ids": sorted({str(it["case_id"]) for it in batch_items}), "items": batch_items,
        })

    for check_type in ("continuity_check", "visual_check"):
        bucket = grouped.get(check_type, [])
        for h_item in (it for it in bucket if int(it["frame_count"]) >= heavy_window_frames):
            _emit_job(check_type, [h_item], True)
        bins: list[dict[str, Any]] = []
        for item in sorted((it for it in bucket if int(it["frame_count"]) < heavy_window_frames), key=lambda x: (-int(x["frame_count"]), str(x["case_id"]))):
            f_cnt, c_id = int(item["frame_count"]), str(item["case_id"])
            target_bin = next((b for b in bins if b["frames"] + f_cnt <= target_frames_per_job and len(b["cases"] | {c_id}) <= max_cases_per_job), None)
            if target_bin is not None:
                target_bin["items"].append(item)
                target_bin["frames"] += f_cnt
                target_bin["cases"].add(c_id)
            else:
                bins.append({"items": [item], "frames": f_cnt, "cases": {c_id}})
        for b in bins:
            _emit_job(check_type, b["items"], False)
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
        elif raw_path.startswith("slices/") or not raw_path.startswith("/"):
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
    plan = load_json(plan_path)
    old_run_dir = str(plan.get("run_dir") or "")
    plan["run_dir"], rebased_frames = new_run_abs, 0

    def _rebase_frame_list(frames: Any) -> None:
        nonlocal rebased_frames
        for frame in (frames if isinstance(frames, list) else ()):
            if isinstance(frame, dict):
                rel_norm = _resolve_portable_frame_rel_path(frame, old_run_dir)
                new_path = os.path.abspath(os.path.join(new_run_abs, rel_norm))
                if os.path.commonpath([real_run_abs, os.path.realpath(new_path)]) != real_run_abs:
                    raise ValueError(f"Rebased frame path escapes run_dir: {rel_norm!r}")
                if not os.path.isfile(new_path):
                    raise FileNotFoundError(f"Missing rebased slice PNG: {new_path}")
                frame["rel_path"], frame["path"] = rel_norm, new_path
                rebased_frames += 1

    for job in (jobs := plan.get("jobs") or []):
        if isinstance(job, dict):
            _rebase_frame_list(job.get("frames"))
            for item in job.get("items") or []:
                if isinstance(item, dict):
                    _rebase_frame_list(item.get("frames"))
    save_json(plan_path, plan)
    return {"audit_plan_path": plan_path, "run_dir": new_run_abs, "rebased_frames": rebased_frames, "job_count": len(jobs)}


def is_failed_manifest_case(item: dict[str, Any]) -> bool:
    return bool(
        str(item.get("status") or "").strip().lower() == "failed" or item.get("failure_reason")
        or item.get("integrity_verified") is False or (item.get("exit_code") is not None and int(item["exit_code"]) != 0)
    )


def _normalize_case_id(raw: Any) -> str:
    return "" if raw is None else str(raw).strip()


def _discover_cases(run_dir: str, manifest: dict[str, Any] | None) -> list[dict[str, Any]]:
    if manifest is not None:
        return [
            it
            for it in (manifest.get("cases") or [])
            if isinstance(it, dict) and _normalize_case_id(it.get("case_id")) and not is_failed_manifest_case(it)
        ]
    cases_root = os.path.join(run_dir, "cases")
    if not os.path.isdir(cases_root):
        return []
    return [
        {
            "case_id": entry, "video": os.path.join("cases", entry, "video.mp4"),
            "recording_meta": os.path.join("cases", entry, "recording_meta.json"),
            "probe_log": os.path.join("cases", entry, "probe.jsonl") if os.path.isfile(os.path.join(cases_root, entry, "probe.jsonl")) else None,
        }
        for entry in sorted(os.listdir(cases_root))
        if os.path.isdir(os.path.join(cases_root, entry)) and os.path.isfile(os.path.join(cases_root, entry, "video.mp4"))
    ]


def _pick_settled_indices(
    frame_table: list[dict[str, Any]], covered_ranges: list[tuple[int, int]],
    probe_init_pts: float | None = None, window_pts_ranges: list[tuple[float, float]] | None = None, min_idle_gap_sec: float = 0.20,
) -> list[int]:
    n = len(frame_table)
    if n <= 1:
        return [0] if n == 1 else []
    pts_list = [float(r["pts_sec"]) for r in frame_table]
    if covered_ranges:
        first_s, last_e = max(0, min(n - 1, covered_ranges[0][0])), max(0, min(n - 1, covered_ranges[-1][1]))
        launch_guard = (probe_init_pts + 0.40) if probe_init_pts is not None else 0.0
        pre = [idx for idx in range(first_s) if pts_list[idx] > launch_guard]
        picks = {pre[-1] if pre else first_s, last_e}
        for (_s, end_t), (next_t, _e) in zip(window_pts_ranges or [], (window_pts_ranges or [])[1:]):
            if float(next_t) - float(end_t) >= min_idle_gap_sec:
                mid_t = 0.5 * (float(end_t) + float(next_t))
                interior = [k for k, pt in enumerate(pts_list) if (float(end_t) + 0.02) < pt < (float(next_t) - 0.02)]
                picks.add(min(interior, key=lambda k: abs(pts_list[k] - mid_t)) if interior else max(0, min(n - 1, bisect.bisect_right(pts_list, mid_t) - 1)))
        return sorted(picks)
    if probe_init_pts is not None:
        interior = [k for k, pt in enumerate(pts_list) if (probe_init_pts + 0.50) < pt < (pts_list[-1] - 0.50)]
        pts_src = interior or (list(range(1, n - 1)) if n >= 3 else [n // 2])
        return pts_src if (interior and len(interior) <= 3) else sorted({pts_src[0], pts_src[len(pts_src) // 2], pts_src[-1]})
    return sorted({0, n // 2, n - 1})


def _require_target_fps(meta_path: str, case_id: str) -> tuple[dict[str, Any], float]:
    if not os.path.isfile(meta_path):
        raise ValueError(f"Missing recording_meta.json for case {case_id}: {meta_path}")
    rec_meta = load_json(meta_path)
    raw_fps = rec_meta.get("target_fps")
    if isinstance(raw_fps, bool) or not isinstance(raw_fps, (int, float)) or not math.isfinite(float(raw_fps)) or float(raw_fps) <= 0.0:
        raise ValueError(f"Missing or invalid target_fps in {meta_path}: {raw_fps!r}")
    return rec_meta, float(raw_fps)


def _extract_settled_grid_frames(
    video_path: str, out_dir: str, frame_table: list[dict[str, Any]], indices: list[int],
    target_fps: float, skip_extract: bool = False, coded_pool: dict[int, str] | None = None, run_abs: str | None = None,
) -> list[dict[str, Any]]:
    if not skip_extract:
        for fn in (os.listdir(out_dir) if os.path.exists(out_dir) else ()):
            if fn.endswith(".png"):
                os.remove(os.path.join(out_dir, fn))
        os.makedirs(out_dir, exist_ok=True)
    seen_grid, results = set(), []
    for idx in sorted(set(indices)):
        pts_sec = float(frame_table[idx]["pts_sec"])
        if (grid_n := map_time_to_frame_index(pts_sec, target_fps)) in seen_grid:
            continue
        seen_grid.add(grid_n)
        dst = os.path.join(out_dir, filename := f"frame_{grid_n:05d}.png")
        if not skip_extract:
            if coded_pool is not None and idx in coded_pool:
                link_or_copy_file(coded_pool[idx], dst)
            else:
                tmp_dir = os.path.join(out_dir, f"_tmp_{idx}")
                os.replace(extract_frame_slice(video_path, tmp_dir, idx, idx)[0], dst)
                os.rmdir(tmp_dir)
        entry = {"path": dst, "filename": filename, "frame_index": grid_n, "coded_index": idx, "pts_sec": round(pts_sec, 6), "pict_type": frame_table[idx]["pict_type"]}
        if run_abs:
            entry["rel_path"] = os.path.relpath(dst, run_abs).replace(os.sep, "/")
        results.append(entry)
    return results


def _plan_case_windows(
    run_abs: str, case_id: str, probe_path: str, record_start_media: float, frame_table: list[dict[str, Any]],
    target_fps: float, hard_max_frames_per_window: int, overlap_frames: int, min_update_window_sec: float,
    filter_micro_update_windows: bool, dedup_static_holds: bool,
) -> tuple[list[tuple[int, int]], list[tuple[float, float]], list[tuple[str, list[dict[str, Any]]]], list[dict[str, Any]], float | None, int]:
    with open(probe_path, "r", encoding="utf-8") as fh:
        parsed = parse_probe_jsonl(fh.read())
    probe_init_pts = float(parsed["probe_init"]["media_time"]) - record_start_media if parsed.get("probe_init") and "media_time" in parsed["probe_init"] else None
    pts_list = [float(r["pts_sec"]) for r in frame_table]
    max_grid_n = map_time_to_frame_index(max(0.0, pts_list[-1]), target_fps)
    window_ranges, window_pts_ranges, planned_segments, items, filtered_micro = [], [], [], [], 0

    for w in parsed["windows"]:
        wid = int(w["window_id"])
        win_signals = [sc for sc in parsed["signal_changes"] if int(sc.get("window_id", -1)) == wid]
        if filter_micro_update_windows and is_micro_update_only_window(w, win_signals, min_update_window_sec):
            filtered_micro += 1
            continue
        target_s, target_e = float(w["start_media_time"]) - record_start_media, float(w["end_media_time"]) - record_start_media
        n_start = min(max_grid_n, map_time_to_frame_index(max(0.0, target_s), target_fps))
        n_end = min(max_grid_n, max(n_start, int(math.ceil(max(0.0, target_e) * target_fps - 1e-6))))
        window_ranges.append((lookup_coded_index_at_grid_frame(pts_list, n_start, target_fps), lookup_coded_index_at_grid_frame(pts_list, n_end, target_fps)))
        window_pts_ranges.append((target_s, target_e))

        segments = split_extreme_window(n_start, n_end, hard_max_frames_per_window, overlap_frames)
        for seg_idx, (seg_n_s, seg_n_e) in enumerate(segments, start=1):
            suffix = "" if len(segments) == 1 else f"_part{seg_idx}"
            slice_dir = os.path.join(run_abs, "slices", case_id, f"window_{wid}{suffix}")
            frames_meta = [
                {"path": os.path.join(slice_dir, str(e["filename"])), "rel_path": os.path.relpath(os.path.join(slice_dir, str(e["filename"])), run_abs).replace(os.sep, "/"), **e}
                for e in plan_fixed_fps_window_frames(frame_table, seg_n_s, seg_n_e, target_fps)
            ]
            if dedup_static_holds:
                frames_meta = deduplicate_static_hold_frames(frames_meta)
            planned_segments.append((slice_dir, frames_meta))
            kept_grid = [int(e["frame_index"]) for e in frames_meta if "frame_index" in e]
            milestones = [
                {
                    "category": sc.get("category"), "active": int(sc.get("active", 0)), "pts_sec": round(sc_pts, 4),
                    "nearest_frame": f"frame_{(min(kept_grid, key=lambda idx: abs(idx - m_grid_n)) if kept_grid else m_grid_n):05d}.png",
                }
                for sc in win_signals
                for sc_pts in (float(sc["media_time"]) - record_start_media,)
                for m_grid_n in (max(seg_n_s, min(seg_n_e, map_time_to_frame_index(max(0.0, sc_pts), target_fps))),)
            ]
            items.append({
                "item_id": f"{case_id}:window_{wid}{suffix}", "case_id": case_id, "check_type": "continuity_check",
                "window_id": wid, "segment_index": seg_idx, "segment_count": len(segments),
                "reasons": list(w.get("reasons", [])), "max_touches": int(w.get("max_touches", 0)),
                "max_gestures": int(w.get("max_gestures", 0)), "max_scrolls": int(w.get("max_scrolls", 0)),
                "target_fps": target_fps, "target_pts_range": [round(target_s, 4), round(target_e, 4)],
                "rounded_frame_range": [seg_n_s, seg_n_e], "frame_count": len(frames_meta),
                "milestones": milestones, "frames": frames_meta,
            })
    return window_ranges, window_pts_ranges, planned_segments, items, probe_init_pts, filtered_micro


def prepare_audit_jobs(
    run_dir: str, target_frames_per_job: int = 80, max_cases_per_job: int = 10, heavy_window_frames: int = 40,
    hard_max_frames_per_window: int = 120, overlap_frames: int = 2, skip_extract: bool = False,
    min_update_window_sec: float = 0.02, filter_micro_update_windows: bool = True, dedup_static_holds: bool = False,
) -> dict[str, Any]:
    """Read disk artifacts under `run_dir`, slice 0-based fixed-FPS grid PNGs, and write `audit_plan.json`."""
    run_abs = os.path.abspath(run_dir)
    manifest = load_json(mp) if os.path.isfile(mp := os.path.join(run_abs, "run_manifest.json")) else None
    cases, items, filtered_micro = _discover_cases(run_abs, manifest), [], 0

    for c in cases:
        case_id = _normalize_case_id(c.get("case_id"))
        video_path = os.path.join(run_abs, str(c["video"]))
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Missing video for case {case_id}: {video_path}")
        if not (frame_table := read_decoded_frame_table(video_path)):
            continue
        meta_path = os.path.join(run_abs, str(c["recording_meta"])) if c.get("recording_meta") else os.path.join(run_abs, "cases", case_id, "recording_meta.json")
        rec_meta, target_fps = _require_target_fps(meta_path, case_id)
        record_start_media = float(rec_meta["record_start_media_time"]) if "record_start_media_time" in rec_meta else None
        probe_path = os.path.join(run_abs, str(c["probe_log"])) if c.get("probe_log") else None

        window_ranges, window_pts_ranges, planned_segments, probe_init_pts = [], [], [], None
        if probe_path and os.path.isfile(probe_path) and record_start_media is not None:
            window_ranges, window_pts_ranges, planned_segments, case_items, probe_init_pts, case_filtered = _plan_case_windows(
                run_abs, case_id, probe_path, record_start_media, frame_table, target_fps,
                hard_max_frames_per_window, overlap_frames, min_update_window_sec, filter_micro_update_windows, dedup_static_holds,
            )
            items.extend(case_items)
            filtered_micro += case_filtered

        settled_indices = _pick_settled_indices(frame_table, window_ranges, probe_init_pts, window_pts_ranges)
        needed_coded = {int(e["coded_index"]) for _, seg in planned_segments for e in seg if "coded_index" in e} | {int(i) for i in settled_indices}
        pool_dir, coded_pool = os.path.join(run_abs, "slices", case_id, "_coded_pool"), None
        try:
            if not skip_extract and needed_coded:
                coded_pool = extract_coded_frame_set(video_path, pool_dir, needed_coded)
                for slice_dir, seg_frames in planned_segments:
                    _reset_dir(slice_dir)
                    for entry in seg_frames:
                        link_or_copy_file(coded_pool[int(entry["coded_index"])], str(entry["path"]))
            if settled_indices:
                vis_meta = _extract_settled_grid_frames(
                    video_path, os.path.join(run_abs, "slices", case_id, "visual"),
                    frame_table, settled_indices, target_fps, skip_extract, coded_pool, run_abs,
                )
                items.append({"item_id": f"{case_id}:visual_settled", "case_id": case_id, "check_type": "visual_check", "target_fps": target_fps, "frame_count": len(vis_meta), "frames": vis_meta})
        finally:
            if os.path.exists(pool_dir):
                shutil.rmtree(pool_dir, ignore_errors=True)

    jobs, md = schedule_audit_jobs(items, target_frames_per_job, max_cases_per_job, heavy_window_frames), manifest or {}
    plan = {
        "session_id": md.get("session_id", os.path.basename(os.path.dirname(run_abs))),
        "run_index": md.get("run_index", 1), "run_dir": run_abs, "platform": md.get("platform", ""),
        "case_count": len(cases), "job_count": len(jobs),
        "continuity_job_count": sum(1 for j in jobs if j["check_type"] == "continuity_check"),
        "visual_job_count": sum(1 for j in jobs if j["check_type"] == "visual_check"),
        "filtered_micro_update_windows": filtered_micro,
        "scheduling": {
            "target_frames_per_job": target_frames_per_job, "max_cases_per_job": max_cases_per_job,
            "heavy_window_frames": heavy_window_frames, "hard_max_frames_per_window": hard_max_frames_per_window,
            "overlap_frames": overlap_frames, "min_update_window_sec": min_update_window_sec,
            "filter_micro_update_windows": filter_micro_update_windows, "filtered_micro_update_windows": filtered_micro,
            "dedup_static_holds": dedup_static_holds,
        },
        "jobs": jobs,
    }
    plan_path = os.path.join(run_abs, "audit_plan.json")
    save_json(plan_path, plan)
    return {
        "audit_plan_path": plan_path, "session_id": plan["session_id"], "run_index": plan["run_index"],
        "case_count": plan["case_count"], "job_count": plan["job_count"],
        "continuity_job_count": plan["continuity_job_count"], "visual_job_count": plan["visual_job_count"],
        "filtered_micro_update_windows": filtered_micro,
    }
