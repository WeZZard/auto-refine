"""Decoded video frame table, probe-bounded audit scheduling, and fixed-FPS PNG slicing (Layer 1)."""

from __future__ import annotations

import bisect
import json
import math
import os
import shutil
import subprocess
from typing import Any

from _autorefine.common import link_or_copy_file

# --- capture/frame_table.py ---

def read_decoded_frame_table(video_path: str) -> list[dict[str, Any]]:
    """Read ordered 1-to-1 decoded frame metadata (`index`, `pts_sec`, `pict_type`) via ffprobe."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pts_time,pict_type",
            "-of",
            "csv=p=0",
            video_path,
        ],
        text=True,
    )
    table: list[dict[str, Any]] = []
    for line in out.splitlines():
        raw = line.strip()
        if not raw:
            continue
        parts = [p.strip() for p in raw.split(",")]
        pts_tok = parts[0] if parts else ""
        ptype = parts[1] if len(parts) > 1 and parts[1] else "?"
        if not pts_tok or pts_tok.upper() == "N/A":
            continue
        table.append({"index": len(table), "pts_sec": float(pts_tok), "pict_type": ptype})
    return table


def map_time_to_frame_index(time_sec: float, fps: float) -> int:
    """Map continuous video time `time_sec >= 0` onto the 0-based fixed-FPS grid index."""
    rate = float(fps)
    if not math.isfinite(rate) or rate <= 0.0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    return max(0, int(math.floor(max(0.0, float(time_sec)) * rate + 1e-6)))


def lookup_coded_index_at_grid_frame(pts_list: list[float], frame_index: int, fps: float) -> int:
    """Return the latest decoded frame index active at 0-based grid slot `frame_index`."""
    if not pts_list:
        raise ValueError("Cannot lookup coded index in empty pts_list")
    rate = float(fps)
    if not math.isfinite(rate) or rate <= 0.0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    t_n = max(0, int(frame_index)) / rate
    idx = bisect.bisect_right(pts_list, t_n + 1e-6) - 1
    return max(0, min(len(pts_list) - 1, idx))


def plan_fixed_fps_window_frames(
    frame_table: list[dict[str, Any]],
    start_frame_idx: int,
    end_frame_idx: int,
    fps: float,
) -> list[dict[str, Any]]:
    """Plan 0-based fixed-FPS grid slots `[start_frame_idx .. end_frame_idx]` mapped to coded frames."""
    if not frame_table:
        raise ValueError("Cannot plan frames on empty frame_table")
    rate = float(fps)
    if not math.isfinite(rate) or rate <= 0.0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    if end_frame_idx < start_frame_idx:
        raise ValueError(f"end_frame_idx ({end_frame_idx}) must be >= start_frame_idx ({start_frame_idx})")

    start_n = max(0, int(start_frame_idx))
    end_n = max(start_n, int(end_frame_idx))
    pts_list = [float(row["pts_sec"]) for row in frame_table]
    seen_coded: set[int] = set()
    planned: list[dict[str, Any]] = []

    for n in range(start_n, end_n + 1):
        coded_idx = lookup_coded_index_at_grid_frame(pts_list, n, rate)
        is_hold = coded_idx in seen_coded
        seen_coded.add(coded_idx)
        row = frame_table[coded_idx]
        planned.append(
            {
                "frame_index": n,
                "filename": f"frame_{n:05d}.png",
                "coded_index": coded_idx,
                "pts_sec": round(n / rate, 6),
                "coded_pts_sec": round(float(row["pts_sec"]), 6),
                "pict_type": str(row["pict_type"]),
                "is_hold_frame": is_hold,
            }
        )
    return planned


def extract_frame_slice(
    video_path: str,
    out_dir: str,
    start_idx: int,
    end_idx: int,
) -> list[str]:
    """Extract exact coded frames `[start_idx .. end_idx]` (0-based inclusive) 1-to-1."""
    if end_idx < start_idx:
        raise ValueError(f"end_idx ({end_idx}) must be >= start_idx ({start_idx})")
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    expected_count = end_idx - start_idx + 1
    pattern = os.path.join(out_dir, "frame_%05d.png")
    vf_expr = f"select='between(n\\,{start_idx}\\,{end_idx})',setpts=N"
    subprocess.check_call(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            video_path,
            "-vf",
            vf_expr,
            "-fps_mode",
            "passthrough",
            "-start_number",
            str(start_idx + 1),
            pattern,
        ]
    )
    extracted = sorted(f for f in os.listdir(out_dir) if f.startswith("frame_") and f.endswith(".png"))
    if len(extracted) != expected_count:
        raise RuntimeError(
            f"Slice extraction count mismatch for [{start_idx}..{end_idx}] in {video_path}: "
            f"expected {expected_count}, got {len(extracted)}"
        )
    return [os.path.join(out_dir, fn) for fn in extracted]


def extract_fixed_fps_window_slice(
    video_path: str,
    out_dir: str,
    frame_table: list[dict[str, Any]],
    start_frame_idx: int,
    end_frame_idx: int,
    fps: float,
) -> list[dict[str, Any]]:
    """Extract unique coded frames for 0-based fixed-FPS grid slots into `out_dir/frame_<n:05d>.png`."""
    planned = plan_fixed_fps_window_frames(
        frame_table=frame_table,
        start_frame_idx=start_frame_idx,
        end_frame_idx=end_frame_idx,
        fps=fps,
    )
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    coded_indices = [int(entry["coded_index"]) for entry in planned]
    min_coded, max_coded = min(coded_indices), max(coded_indices)
    coded_dir = os.path.join(out_dir, "_coded")
    coded_paths = extract_frame_slice(video_path, coded_dir, min_coded, max_coded)
    coded_by_idx = {min_coded + i: coded_paths[i] for i in range(len(coded_paths))}

    placed_first_by_idx: dict[int, str] = {}
    frames_meta: list[dict[str, Any]] = []
    for entry in planned:
        coded_idx = int(entry["coded_index"])
        dst_path = os.path.join(out_dir, str(entry["filename"]))
        if coded_idx not in placed_first_by_idx:
            os.replace(coded_by_idx[coded_idx], dst_path)
            placed_first_by_idx[coded_idx] = dst_path
        else:
            link_or_copy_file(placed_first_by_idx[coded_idx], dst_path)
        frames_meta.append({"path": dst_path, **entry})

    shutil.rmtree(coded_dir, ignore_errors=True)
    return frames_meta


def extract_coded_frame_set(
    video_path: str,
    out_dir: str,
    coded_indices: list[int] | set[int],
) -> dict[int, str]:
    """Decode an arbitrary set of 0-based coded frame indices in a single `ffmpeg` pass."""
    sorted_idx = sorted({int(idx) for idx in coded_indices if int(idx) >= 0})
    if not sorted_idx:
        return {}
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    runs: list[tuple[int, int]] = []
    run_start = sorted_idx[0]
    run_prev = sorted_idx[0]
    for idx in sorted_idx[1:]:
        if idx == run_prev + 1:
            run_prev = idx
        else:
            runs.append((run_start, run_prev))
            run_start = idx
            run_prev = idx
    runs.append((run_start, run_prev))

    select_expr = "+".join(f"eq(n\\,{a})" if a == b else f"between(n\\,{a}\\,{b})" for a, b in runs)
    pattern = os.path.join(out_dir, "pool_%05d.png")
    subprocess.check_call(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            video_path,
            "-vf",
            f"select='{select_expr}',setpts=N",
            "-fps_mode",
            "passthrough",
            "-start_number",
            "1",
            pattern,
        ]
    )
    extracted = sorted(f for f in os.listdir(out_dir) if f.startswith("pool_") and f.endswith(".png"))
    if len(extracted) != len(sorted_idx):
        raise RuntimeError(
            f"Coded frame pool count mismatch for {video_path}: expected {len(sorted_idx)}, got {len(extracted)}"
        )
    return {coded_idx: os.path.join(out_dir, extracted[pos]) for pos, coded_idx in enumerate(sorted_idx)}


# --- capture/single_app_scheduler.py ---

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


# --- capture/single_app_slicer.py ---

def is_failed_manifest_case(item: dict[str, Any]) -> bool:
    if str(item.get("status") or "").strip().lower() == "failed":
        return True
    if item.get("failure_reason"):
        return True
    if item.get("integrity_verified") is False:
        return True
    exit_code = item.get("exit_code")
    if exit_code is not None and int(exit_code) != 0:
        return True
    return False


def _discover_cases(run_dir: str) -> list[dict[str, Any]]:
    cases_by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []
    skipped_failed_ids: set[str] = set()

    manifest_path = os.path.join(run_dir, "run_manifest.json")
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        for item in manifest.get("cases") or []:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("case_id", ""))
            if not cid:
                continue
            if is_failed_manifest_case(item):
                skipped_failed_ids.add(cid)
                continue
            cases_by_id[cid] = item
            ordered_ids.append(cid)
        return [cases_by_id[cid] for cid in ordered_ids]

    cases_root = os.path.join(run_dir, "cases")
    if os.path.isdir(cases_root):
        for entry in sorted(os.listdir(cases_root)):
            if entry in cases_by_id or entry in skipped_failed_ids:
                continue
            cdir = os.path.join(cases_root, entry)
            vid = os.path.join(cdir, "video.mp4")
            if os.path.isdir(cdir) and os.path.isfile(vid):
                rel = os.path.join("cases", entry)
                cases_by_id[entry] = {
                    "case_id": entry,
                    "video": os.path.join(rel, "video.mp4"),
                    "recording_meta": os.path.join(rel, "recording_meta.json"),
                    "probe_log": os.path.join(rel, "probe.jsonl")
                    if os.path.isfile(os.path.join(cdir, "probe.jsonl"))
                    else None,
                }
                ordered_ids.append(entry)

    return [cases_by_id[cid] for cid in ordered_ids]


def _pick_settled_indices(
    frame_table: list[dict[str, Any]],
    covered_ranges: list[tuple[int, int]],
    probe_init_pts: float | None = None,
    window_pts_ranges: list[tuple[float, float]] | None = None,
    min_idle_gap_sec: float = 0.20,
) -> list[int]:
    n = len(frame_table)
    if n == 0:
        return []
    if n == 1:
        return [0]

    pts_list = [float(r["pts_sec"]) for r in frame_table]
    if covered_ranges:
        picks: set[int] = set()
        first_s = max(0, min(n - 1, covered_ranges[0][0]))
        last_e = max(0, min(n - 1, covered_ranges[-1][1]))

        launch_guard = (probe_init_pts + 0.40) if probe_init_pts is not None else 0.0
        pre_candidates = [idx for idx in range(0, first_s) if pts_list[idx] > launch_guard]
        picks.add(pre_candidates[-1] if pre_candidates else first_s)

        if window_pts_ranges and len(window_pts_ranges) >= 2:
            for idx in range(len(window_pts_ranges) - 1):
                end_t = float(window_pts_ranges[idx][1])
                next_t = float(window_pts_ranges[idx + 1][0])
                if next_t - end_t < min_idle_gap_sec:
                    continue
                mid_t = 0.5 * (end_t + next_t)
                interior = [k for k, pt in enumerate(pts_list) if (end_t + 0.02) < pt < (next_t - 0.02)]
                if interior:
                    picks.add(min(interior, key=lambda k: abs(pts_list[k] - mid_t)))
                else:
                    picks.add(max(0, min(n - 1, bisect.bisect_right(pts_list, mid_t) - 1)))

        picks.add(last_e)
        return sorted(picks)

    if probe_init_pts is not None:
        last_t = pts_list[-1]
        interior = [k for k, pt in enumerate(pts_list) if (probe_init_pts + 0.50) < pt < (last_t - 0.50)]
        if interior:
            return interior if len(interior) <= 3 else sorted({interior[0], interior[len(interior) // 2], interior[-1]})
        inner_all = list(range(1, n - 1)) if n >= 3 else [n // 2]
        return sorted({inner_all[0], inner_all[len(inner_all) // 2], inner_all[-1]})

    return sorted({0, n // 2, n - 1})


def _require_target_fps(meta_path: str, case_id: str) -> tuple[dict[str, Any], float]:
    if not os.path.isfile(meta_path):
        raise ValueError(f"Missing recording_meta.json for case {case_id}: {meta_path}")
    with open(meta_path, "r", encoding="utf-8") as fh:
        rec_meta = json.load(fh)
    raw_fps = rec_meta.get("target_fps")
    if isinstance(raw_fps, bool) or not isinstance(raw_fps, (int, float)):
        raise ValueError(f"Missing or invalid target_fps in {meta_path}: {raw_fps!r}")
    target_fps = float(raw_fps)
    if not math.isfinite(target_fps) or target_fps <= 0.0:
        raise ValueError(f"target_fps must be positive in {meta_path}: {raw_fps!r}")
    return rec_meta, target_fps


def _extract_settled_grid_frames(
    video_path: str,
    out_dir: str,
    frame_table: list[dict[str, Any]],
    indices: list[int],
    target_fps: float,
    skip_extract: bool = False,
    coded_pool: dict[int, str] | None = None,
    run_abs: str | None = None,
) -> list[dict[str, Any]]:
    if not skip_extract:
        if os.path.exists(out_dir):
            for fn in os.listdir(out_dir):
                if fn.endswith(".png"):
                    os.remove(os.path.join(out_dir, fn))
        os.makedirs(out_dir, exist_ok=True)

    seen_grid: set[int] = set()
    results: list[dict[str, Any]] = []
    for idx in sorted(set(indices)):
        pts_sec = float(frame_table[idx]["pts_sec"])
        grid_n = map_time_to_frame_index(pts_sec, target_fps)
        if grid_n in seen_grid:
            continue
        seen_grid.add(grid_n)
        filename = f"frame_{grid_n:05d}.png"
        dst = os.path.join(out_dir, filename)
        if not skip_extract:
            if coded_pool is not None and idx in coded_pool:
                link_or_copy_file(coded_pool[idx], dst)
            else:
                tmp_dir = os.path.join(out_dir, f"_tmp_{idx}")
                files = extract_frame_slice(video_path, tmp_dir, idx, idx)
                os.replace(files[0], dst)
                os.rmdir(tmp_dir)
        rel_path = os.path.relpath(dst, run_abs).replace(os.sep, "/") if run_abs else None
        entry_meta: dict[str, Any] = {
            "path": dst,
            "filename": filename,
            "frame_index": grid_n,
            "coded_index": idx,
            "pts_sec": round(pts_sec, 6),
            "pict_type": frame_table[idx]["pict_type"],
        }
        if rel_path is not None:
            entry_meta["rel_path"] = rel_path
        results.append(entry_meta)
    return results


def prepare_audit_jobs(
    run_dir: str,
    target_frames_per_job: int = 80,
    max_cases_per_job: int = 10,
    heavy_window_frames: int = 40,
    hard_max_frames_per_window: int = 120,
    overlap_frames: int = 2,
    skip_extract: bool = False,
    min_update_window_sec: float = 0.02,
    filter_micro_update_windows: bool = True,
    dedup_static_holds: bool = False,
) -> dict[str, Any]:
    """Read disk artifacts under `run_dir`, slice 0-based fixed-FPS grid PNGs, and write `audit_plan.json`."""
    run_abs = os.path.abspath(run_dir)
    manifest_path = os.path.join(run_abs, "run_manifest.json")
    manifest: dict[str, Any] = {}
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)

    cases = _discover_cases(run_abs)
    items: list[dict[str, Any]] = []
    filtered_micro_update_windows = 0

    for c in cases:
        case_id = str(c["case_id"])
        video_path = os.path.join(run_abs, str(c["video"]))
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Missing video for case {case_id}: {video_path}")

        frame_table = read_decoded_frame_table(video_path)
        if not frame_table:
            continue

        meta_rel = c.get("recording_meta")
        meta_path = (
            os.path.join(run_abs, str(meta_rel))
            if meta_rel
            else os.path.join(run_abs, "cases", case_id, "recording_meta.json")
        )
        rec_meta, target_fps = _require_target_fps(meta_path, case_id)
        record_start_media: float | None = (
            float(rec_meta["record_start_media_time"]) if "record_start_media_time" in rec_meta else None
        )

        probe_rel = c.get("probe_log")
        probe_path = os.path.join(run_abs, str(probe_rel)) if probe_rel else None

        window_ranges: list[tuple[int, int]] = []
        window_pts_ranges: list[tuple[float, float]] = []
        planned_segments: list[tuple[str, list[dict[str, Any]]]] = []
        needed_coded: set[int] = set()
        probe_init_pts: float | None = None
        if probe_path and os.path.isfile(probe_path) and record_start_media is not None:
            with open(probe_path, "r", encoding="utf-8") as fh:
                parsed = parse_probe_jsonl(fh.read())
            if parsed.get("probe_init") and "media_time" in parsed["probe_init"]:
                probe_init_pts = float(parsed["probe_init"]["media_time"]) - record_start_media
            signals = parsed["signal_changes"]
            pts_list = [float(r["pts_sec"]) for r in frame_table]
            max_grid_n = map_time_to_frame_index(max(0.0, pts_list[-1]), target_fps)

            for w in parsed["windows"]:
                wid = int(w["window_id"])
                win_signals = [sc for sc in signals if int(sc.get("window_id", -1)) == wid]
                if filter_micro_update_windows and is_micro_update_only_window(
                    w, win_signals, min_update_window_sec=min_update_window_sec
                ):
                    filtered_micro_update_windows += 1
                    continue

                target_s = float(w["start_media_time"]) - record_start_media
                target_e = float(w["end_media_time"]) - record_start_media
                n_start = min(max_grid_n, map_time_to_frame_index(max(0.0, target_s), target_fps))
                n_end = min(max_grid_n, max(n_start, int(math.ceil(max(0.0, target_e) * target_fps - 1e-6))))
                coded_s = lookup_coded_index_at_grid_frame(pts_list, n_start, target_fps)
                coded_e = lookup_coded_index_at_grid_frame(pts_list, n_end, target_fps)
                window_ranges.append((coded_s, coded_e))
                window_pts_ranges.append((target_s, target_e))

                segments = split_extreme_window(
                    n_start, n_end, hard_max_frames=hard_max_frames_per_window, overlap_frames=overlap_frames
                )
                for seg_idx, (seg_n_s, seg_n_e) in enumerate(segments, start=1):
                    suffix = "" if len(segments) == 1 else f"_part{seg_idx}"
                    slice_dir = os.path.join(run_abs, "slices", case_id, f"window_{wid}{suffix}")
                    planned = plan_fixed_fps_window_frames(
                        frame_table=frame_table,
                        start_frame_idx=seg_n_s,
                        end_frame_idx=seg_n_e,
                        fps=target_fps,
                    )
                    frames_meta = [
                        {
                            "path": os.path.join(slice_dir, str(entry["filename"])),
                            "rel_path": os.path.relpath(
                                os.path.join(slice_dir, str(entry["filename"])), run_abs
                            ).replace(os.sep, "/"),
                            **entry,
                        }
                        for entry in planned
                    ]
                    if dedup_static_holds:
                        frames_meta = deduplicate_static_hold_frames(frames_meta)

                    planned_segments.append((slice_dir, frames_meta))
                    needed_coded.update(int(entry["coded_index"]) for entry in frames_meta if "coded_index" in entry)
                    kept_grid_indices = [int(entry["frame_index"]) for entry in frames_meta if "frame_index" in entry]

                    win_milestones = []
                    for sc in win_signals:
                        sc_pts = float(sc["media_time"]) - record_start_media
                        m_grid_n = max(seg_n_s, min(seg_n_e, map_time_to_frame_index(max(0.0, sc_pts), target_fps)))
                        if kept_grid_indices:
                            m_grid_n = min(kept_grid_indices, key=lambda idx: abs(idx - m_grid_n))
                        win_milestones.append(
                            {
                                "category": sc.get("category"),
                                "active": int(sc.get("active", 0)),
                                "pts_sec": round(sc_pts, 4),
                                "nearest_frame": f"frame_{m_grid_n:05d}.png",
                            }
                        )

                    items.append(
                        {
                            "item_id": f"{case_id}:window_{wid}{suffix}",
                            "case_id": case_id,
                            "check_type": "continuity_check",
                            "window_id": wid,
                            "segment_index": seg_idx,
                            "segment_count": len(segments),
                            "reasons": list(w.get("reasons", [])),
                            "max_touches": int(w.get("max_touches", 0)),
                            "max_gestures": int(w.get("max_gestures", 0)),
                            "max_scrolls": int(w.get("max_scrolls", 0)),
                            "target_fps": target_fps,
                            "target_pts_range": [round(target_s, 4), round(target_e, 4)],
                            "rounded_frame_range": [seg_n_s, seg_n_e],
                            "frame_count": len(frames_meta),
                            "milestones": win_milestones,
                            "frames": frames_meta,
                        }
                    )

        settled_indices = _pick_settled_indices(
            frame_table,
            window_ranges,
            probe_init_pts=probe_init_pts,
            window_pts_ranges=window_pts_ranges,
        )
        if settled_indices:
            needed_coded.update(int(idx) for idx in settled_indices)

        pool_dir = os.path.join(run_abs, "slices", case_id, "_coded_pool")
        coded_pool: dict[int, str] | None = None
        try:
            if not skip_extract and needed_coded:
                coded_pool = extract_coded_frame_set(video_path=video_path, out_dir=pool_dir, coded_indices=needed_coded)
                for slice_dir, seg_frames in planned_segments:
                    if os.path.exists(slice_dir):
                        shutil.rmtree(slice_dir)
                    os.makedirs(slice_dir, exist_ok=True)
                    for entry in seg_frames:
                        link_or_copy_file(coded_pool[int(entry["coded_index"])], str(entry["path"]))

            if settled_indices:
                vis_dir = os.path.join(run_abs, "slices", case_id, "visual")
                vis_meta = _extract_settled_grid_frames(
                    video_path=video_path,
                    out_dir=vis_dir,
                    frame_table=frame_table,
                    indices=settled_indices,
                    target_fps=target_fps,
                    skip_extract=skip_extract,
                    coded_pool=coded_pool,
                    run_abs=run_abs,
                )
                items.append(
                    {
                        "item_id": f"{case_id}:visual_settled",
                        "case_id": case_id,
                        "check_type": "visual_check",
                        "target_fps": target_fps,
                        "frame_count": len(vis_meta),
                        "frames": vis_meta,
                    }
                )
        finally:
            if os.path.exists(pool_dir):
                shutil.rmtree(pool_dir, ignore_errors=True)

    jobs = schedule_audit_jobs(
        items,
        target_frames_per_job=target_frames_per_job,
        max_cases_per_job=max_cases_per_job,
        heavy_window_frames=heavy_window_frames,
    )

    plan = {
        "session_id": manifest.get("session_id", os.path.basename(os.path.dirname(run_abs))),
        "run_index": manifest.get("run_index", 1),
        "run_dir": run_abs,
        "platform": manifest.get("platform", ""),
        "case_count": len(cases),
        "job_count": len(jobs),
        "continuity_job_count": sum(1 for j in jobs if j["check_type"] == "continuity_check"),
        "visual_job_count": sum(1 for j in jobs if j["check_type"] == "visual_check"),
        "filtered_micro_update_windows": filtered_micro_update_windows,
        "scheduling": {
            "target_frames_per_job": target_frames_per_job,
            "max_cases_per_job": max_cases_per_job,
            "heavy_window_frames": heavy_window_frames,
            "hard_max_frames_per_window": hard_max_frames_per_window,
            "overlap_frames": overlap_frames,
            "min_update_window_sec": min_update_window_sec,
            "filter_micro_update_windows": filter_micro_update_windows,
            "filtered_micro_update_windows": filtered_micro_update_windows,
            "dedup_static_holds": dedup_static_holds,
        },
        "jobs": jobs,
    }

    plan_path = os.path.join(run_abs, "audit_plan.json")
    with open(plan_path, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, indent=2)
        fh.write("\n")

    return {
        "audit_plan_path": plan_path,
        "session_id": plan["session_id"],
        "run_index": plan["run_index"],
        "case_count": plan["case_count"],
        "job_count": plan["job_count"],
        "continuity_job_count": plan["continuity_job_count"],
        "visual_job_count": plan["visual_job_count"],
        "filtered_micro_update_windows": filtered_micro_update_windows,
    }
