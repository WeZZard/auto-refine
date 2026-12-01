#!/usr/bin/env python3
"""
Deterministic on-disk reader, coded-frame rounder, and audit job planner.

Reads a standardized capture directory (`<run_dir>/run_manifest.json` + `cases/`),
maps probe `CACurrentMediaTime()` intervals to real decoded video frames using
`CLOCK_UPTIME_RAW` alignment and `floor`/`ceil` rounding, exports 1-to-1 PNG slices,
and packs audit work into `audit_plan.json` for blind `visual-auditor` subagents.

Performs zero numeric pixel-diff anomaly classification; all continuity verdicts
come from the multimodal auditor reading consecutive PNGs 1-per-turn.
"""

from __future__ import annotations

import argparse
import bisect
import json
import os
import re
import subprocess
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import extract_frames  # noqa: E402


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
    return {
        "probe_init": probe_init,
        "windows": windows,
        "signal_changes": signal_changes,
    }


def round_window_to_frame_indices(
    frame_table: list[dict[str, Any]],
    target_start_pts: float,
    target_end_pts: float,
    close_pts: float | None = None,
) -> tuple[int, int]:
    """
    Round continuous `[target_start_pts, target_end_pts]` onto real coded frame indices:
      - start rounds backward (`floor`): largest index `i` with `pts[i] <= target_start_pts`
      - end rounds forward (`ceil`): smallest index `j` with `pts[j] >= target_end_pts`
      - if `close_pts` is supplied and `pts[j] > close_pts` (meaning no new coded frame
        was emitted before window close because the screen stayed static), reuse `j - 1`,
        which already stayed displayed across `target_end_pts`.
    """
    if not frame_table:
        raise ValueError("Cannot round window onto empty frame_table")

    n = len(frame_table)
    pts_list = [float(row["pts_sec"]) for row in frame_table]

    # Backward floor for start boundary.
    i = bisect.bisect_right(pts_list, target_start_pts) - 1
    if i < 0:
        i = 0
    if i >= n:
        i = n - 1

    # Forward ceil for end boundary, reusing preceding static frame if j falls after close_pts.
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
    """
    Keep normal animations and scrolls unbroken (`<= hard_max_frames`).
    Only split extreme windows (`> hard_max_frames`) with seam overlap.
    """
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
    """
    Pack audit items into balanced jobs using workload-aware First-Fit Decreasing:
      - Heavy items (`frame_count >= heavy_window_frames`) each get an isolated job.
      - Lighter items of the same `check_type` bin-pack up to `target_frames_per_job`
        frames and `max_cases_per_job` distinct cases.
    """
    jobs: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {"continuity_check": [], "visual_check": []}
    for item in items:
        ctype = str(item.get("check_type", "visual_check"))
        grouped.setdefault(ctype, []).append(item)

    def _emit_job(check_type: str, batch_items: list[dict[str, Any]], dedicated: bool) -> dict[str, Any]:
        total_frames = sum(int(it["frame_count"]) for it in batch_items)
        distinct_cases = sorted({str(it["case_id"]) for it in batch_items})
        return {
            "job_index": len(jobs) + 1,
            "job_id": f"job_{len(jobs) + 1:03d}_{check_type}",
            "check_type": check_type,
            "dedicated_heavy_window": dedicated,
            "total_frames": total_frames,
            "case_ids": distinct_cases,
            "items": batch_items,
        }

    for check_type in ("continuity_check", "visual_check"):
        bucket = grouped.get(check_type, [])
        heavy = [it for it in bucket if int(it["frame_count"]) >= heavy_window_frames]
        light = [it for it in bucket if int(it["frame_count"]) < heavy_window_frames]

        for h_item in heavy:
            jobs.append(_emit_job(check_type, [h_item], dedicated=True))

        # First-Fit Decreasing by frame count keeps related work compact within limits.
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


def _discover_cases(run_dir: str) -> list[dict[str, Any]]:
    cases_by_id: dict[str, dict[str, Any]] = {}
    ordered_ids: list[str] = []

    manifest_path = os.path.join(run_dir, "run_manifest.json")
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        for item in manifest.get("cases") or []:
            cid = str(item.get("case_id", ""))
            if cid:
                cases_by_id[cid] = item
                ordered_ids.append(cid)

    cases_root = os.path.join(run_dir, "cases")
    if os.path.isdir(cases_root):
        for entry in sorted(os.listdir(cases_root)):
            if entry in cases_by_id:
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


def compute_scaled_dimensions(width: int, height: int, long_edge: int = 240) -> tuple[int, int]:
    """Scale `(width, height)` so its longest edge is `long_edge`, preserving aspect ratio."""
    w_in = max(1, int(width))
    h_in = max(1, int(height))
    edge = max(16, int(long_edge))
    if h_in > w_in:
        h_out = edge if edge % 2 == 0 else edge + 1
        w_out = max(2, int(round(h_out * (w_in / h_in))))
        if w_out % 2 != 0:
            w_out = max(2, w_out - 1)
        return (w_out, h_out)
    w_out = edge if edge % 2 == 0 else edge + 1
    h_out = max(2, int(round(w_out * (h_in / w_in))))
    if h_out % 2 != 0:
        h_out = max(2, h_out - 1)
    return (w_out, h_out)


def _curate_slice_frames(
    frames_meta: list[dict[str, Any]],
    video_width: int,
    video_height: int,
) -> dict[str, Any]:
    """
    Select high-signal frames from an extracted continuity slice without
    modifying the full slice on disk: start frame, aspect-preserving RGB L1
    peak-motion 3-frame burst, sparse long-window midpoints, and settled end.
    """
    n = len(frames_meta)
    if n <= 6:
        return {
            "selected_indices": list(range(n)),
            "burst_indices": list(range(min(3, n))),
            "peak_l1_diff": 0.0,
        }

    c = n // 2
    peak_diff = 0.0
    first_path = str(frames_meta[0]["path"])
    slice_dir = os.path.dirname(first_path)
    m = re.match(r"frame_(\d+)\.png$", os.path.basename(first_path))
    if m and os.path.isfile(first_path):
        start_num = int(m.group(1))
        scale_w, scale_h = compute_scaled_dimensions(video_width, video_height, long_edge=240)
        frame_bytes = scale_w * scale_h * 3
        cmd = [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "image2",
            "-start_number",
            str(start_num),
            "-i",
            os.path.join(slice_dir, "frame_%05d.png"),
            "-frames:v",
            str(n),
            "-vf",
            f"setpts=N/25/TB,scale={scale_w}:{scale_h}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdout is not None
        prev = proc.stdout.read(frame_bytes)
        idx = 1
        best_diff = -1.0
        while len(prev) == frame_bytes and idx < n:
            curr = proc.stdout.read(frame_bytes)
            if len(curr) != frame_bytes:
                break
            diff = float(sum(abs(a - b) for a, b in zip(prev[::6], curr[::6])))
            if diff > best_diff:
                best_diff = diff
                c = idx
            prev = curr
            idx += 1
        proc.wait()
        if best_diff >= 0.0:
            peak_diff = best_diff

    c = max(1, min(n - 2, c))
    burst = [c - 1, c, c + 1]
    picks = {0, *burst, n - 1}
    if n >= 45:
        for frac in (0.33, 0.66):
            picks.add(max(1, min(n - 2, int(round((n - 1) * frac)))))
    selected = sorted(picks)[:12]
    return {
        "selected_indices": selected,
        "burst_indices": burst,
        "peak_l1_diff": round(peak_diff, 2),
    }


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

        # Initial settled UI prior to window_1 while avoiding pre-render launch blanks.
        launch_guard = (probe_init_pts + 0.40) if probe_init_pts is not None else 0.0
        pre_candidates = [idx for idx in range(0, first_s) if pts_list[idx] > launch_guard]
        if pre_candidates:
            picks.add(pre_candidates[-1])
        else:
            picks.add(first_s)

        # Inter-window idle gap midpoints.
        if window_pts_ranges and len(window_pts_ranges) >= 2:
            for idx in range(len(window_pts_ranges) - 1):
                end_t = float(window_pts_ranges[idx][1])
                next_t = float(window_pts_ranges[idx + 1][0])
                if next_t - end_t < min_idle_gap_sec:
                    continue
                mid_t = 0.5 * (end_t + next_t)
                interior = [
                    k
                    for k, pt in enumerate(pts_list)
                    if (end_t + 0.02) < pt < (next_t - 0.02)
                ]
                if interior:
                    best_k = min(interior, key=lambda k: abs(pts_list[k] - mid_t))
                    picks.add(best_k)
                else:
                    floor_k = max(0, min(n - 1, bisect.bisect_right(pts_list, mid_t) - 1))
                    picks.add(floor_k)

        picks.add(last_e)
        return sorted(picks)

    if probe_init_pts is not None:
        last_t = pts_list[-1]
        interior = [
            k
            for k, pt in enumerate(pts_list)
            if (probe_init_pts + 0.50) < pt < (last_t - 0.50)
        ]
        if interior:
            if len(interior) <= 3:
                return interior
            return sorted({interior[0], interior[len(interior) // 2], interior[-1]})
        inner_all = list(range(1, n - 1)) if n >= 3 else [n // 2]
        return sorted({inner_all[0], inner_all[len(inner_all) // 2], inner_all[-1]})

    return sorted({0, n // 2, n - 1})


def _extract_selected_indices_sparse(video_path: str, out_dir: str, indices: list[int]) -> list[str]:
    """Extract specific sparse coded frames `[idx, ...]` preserving `frame_<idx+1:05d>.png` names."""
    if os.path.exists(out_dir):
        for fn in os.listdir(out_dir):
            if fn.endswith(".png"):
                os.remove(os.path.join(out_dir, fn))
    os.makedirs(out_dir, exist_ok=True)
    paths: list[str] = []
    for idx in sorted(set(indices)):
        tmp_dir = os.path.join(out_dir, f"_tmp_{idx}")
        files = extract_frames.extract_frame_slice(video_path, tmp_dir, idx, idx)
        dst = os.path.join(out_dir, f"frame_{idx + 1:05d}.png")
        os.replace(files[0], dst)
        os.rmdir(tmp_dir)
        paths.append(dst)
    return paths


def prepare_audit_jobs(
    run_dir: str,
    target_frames_per_job: int = 80,
    max_cases_per_job: int = 10,
    heavy_window_frames: int = 40,
    hard_max_frames_per_window: int = 120,
    overlap_frames: int = 2,
    skip_extract: bool = False,
    curate: bool = False,
) -> dict[str, Any]:
    """Read disk artifacts under `run_dir`, slice rounded coded frames, and write `audit_plan.json`."""
    run_abs = os.path.abspath(run_dir)
    manifest_path = os.path.join(run_abs, "run_manifest.json")
    manifest: dict[str, Any] = {}
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)

    cases = _discover_cases(run_abs)
    items: list[dict[str, Any]] = []
    curated_manifest: dict[str, list[dict[str, Any]]] = {}

    for c in cases:
        case_id = str(c["case_id"])
        video_path = os.path.join(run_abs, str(c["video"]))
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Missing video for case {case_id}: {video_path}")

        frame_table = extract_frames.read_decoded_frame_table(video_path)
        if not frame_table:
            continue
        vid_w, vid_h = extract_frames.probe_video_dimensions(video_path)

        meta_rel = c.get("recording_meta")
        meta_path = os.path.join(run_abs, str(meta_rel)) if meta_rel else os.path.join(run_abs, "cases", case_id, "recording_meta.json")
        record_start_media: float | None = None
        if os.path.isfile(meta_path):
            with open(meta_path, "r", encoding="utf-8") as fh:
                rec_meta = json.load(fh)
            if "record_start_media_time" in rec_meta:
                record_start_media = float(rec_meta["record_start_media_time"])

        probe_rel = c.get("probe_log")
        probe_path = os.path.join(run_abs, str(probe_rel)) if probe_rel else None

        window_ranges: list[tuple[int, int]] = []
        window_pts_ranges: list[tuple[float, float]] = []
        probe_init_pts: float | None = None
        if probe_path and os.path.isfile(probe_path) and record_start_media is not None:
            with open(probe_path, "r", encoding="utf-8") as fh:
                parsed = parse_probe_jsonl(fh.read())
            if parsed.get("probe_init") and "media_time" in parsed["probe_init"]:
                probe_init_pts = float(parsed["probe_init"]["media_time"]) - record_start_media
            signals = parsed["signal_changes"]
            pts_list = [float(r["pts_sec"]) for r in frame_table]
            nominal_fps = extract_frames.read_stream_nominal_fps(video_path, max_fps=60.0)

            for w in parsed["windows"]:
                wid = int(w["window_id"])
                target_s = float(w["start_media_time"]) - record_start_media
                target_e = float(w["end_media_time"]) - record_start_media
                close_pts = (float(w["close_media_time"]) - record_start_media) if "close_media_time" in w else None
                start_i, end_j = round_window_to_frame_indices(frame_table, target_s, target_e, close_pts=close_pts)
                window_ranges.append((start_i, end_j))
                window_pts_ranges.append((target_s, target_e))

                segments = split_extreme_window(
                    start_i,
                    end_j,
                    hard_max_frames=hard_max_frames_per_window,
                    overlap_frames=overlap_frames,
                )
                for seg_idx, (seg_s, seg_e) in enumerate(segments, start=1):
                    suffix = "" if len(segments) == 1 else f"_part{seg_idx}"
                    slice_dir = os.path.join(run_abs, "slices", case_id, f"window_{wid}{suffix}")
                    seg_target_s = target_s if seg_idx == 1 else pts_list[seg_s]
                    seg_target_e = target_e if seg_idx == len(segments) else pts_list[seg_e]
                    if skip_extract:
                        planned = extract_frames.plan_vfr_window_frames(
                            frame_table=frame_table,
                            start_idx=seg_s,
                            end_idx=seg_e,
                            target_start_pts=seg_target_s,
                            target_end_pts=seg_target_e,
                            nominal_fps=nominal_fps,
                        )
                        frames_meta = [
                            {
                                "path": os.path.join(slice_dir, f"frame_{seg_s + 1 + offset:05d}.png"),
                                "filename": f"frame_{seg_s + 1 + offset:05d}.png",
                                "coded_index": int(entry["coded_index"]),
                                "pts_sec": float(entry["pts_sec"]),
                                "display_pts_sec": float(entry["display_pts_sec"]),
                                "pict_type": str(entry["pict_type"]),
                                "is_hold_frame": bool(entry["is_hold_frame"]),
                            }
                            for offset, entry in enumerate(planned)
                        ]
                    else:
                        frames_meta = extract_frames.extract_vfr_window_slice(
                            video_path=video_path,
                            out_dir=slice_dir,
                            frame_table=frame_table,
                            start_idx=seg_s,
                            end_idx=seg_e,
                            target_start_pts=seg_target_s,
                            target_end_pts=seg_target_e,
                            nominal_fps=nominal_fps,
                        )

                    first_filename_by_coded: dict[int, str] = {}
                    for fm in frames_meta:
                        cidx = int(fm["coded_index"])
                        if cidx not in first_filename_by_coded:
                            first_filename_by_coded[cidx] = str(fm["filename"])

                    win_milestones = []
                    for sc in signals:
                        if int(sc.get("window_id", -1)) != wid:
                            continue
                        sc_pts = float(sc["media_time"]) - record_start_media
                        m_idx = bisect.bisect_left(pts_list, sc_pts)
                        m_idx = max(seg_s, min(seg_e, m_idx))
                        nearest_fn = first_filename_by_coded.get(m_idx, f"frame_{m_idx + 1:05d}.png")
                        win_milestones.append(
                            {
                                "category": sc.get("category"),
                                "active": int(sc.get("active", 0)),
                                "pts_sec": round(sc_pts, 4),
                                "nearest_frame": nearest_fn,
                            }
                        )

                    full_count = len(frames_meta)
                    packed_frames = frames_meta
                    item_id = f"{case_id}:window_{wid}{suffix}"
                    if curate:
                        cur_info = _curate_slice_frames(frames_meta, vid_w, vid_h)
                        sel_indices = cur_info["selected_indices"]
                        burst_indices = cur_info["burst_indices"]
                        packed_frames = [frames_meta[i] for i in sel_indices]
                        curated_manifest.setdefault(case_id, []).append(
                            {
                                "item_id": item_id,
                                "pts_range": [round(target_s, 4), round(target_e, 4)],
                                "full_frame_count": full_count,
                                "curated_frame_count": len(packed_frames),
                                "peak_l1_diff": cur_info["peak_l1_diff"],
                                "start": frames_meta[0]["path"],
                                "burst_triple": [frames_meta[i]["path"] for i in burst_indices],
                                "settled_end": frames_meta[-1]["path"],
                                "curated_paths": [f["path"] for f in packed_frames],
                            }
                        )

                    item_entry: dict[str, Any] = {
                        "item_id": item_id,
                        "case_id": case_id,
                        "check_type": "continuity_check",
                        "window_id": wid,
                        "segment_index": seg_idx,
                        "segment_count": len(segments),
                        "reasons": list(w.get("reasons", [])),
                        "max_touches": int(w.get("max_touches", 0)),
                        "max_gestures": int(w.get("max_gestures", 0)),
                        "max_scrolls": int(w.get("max_scrolls", 0)),
                        "target_pts_range": [round(target_s, 4), round(target_e, 4)],
                        "rounded_frame_range": [seg_s, seg_e],
                        "frame_count": len(packed_frames),
                        "milestones": win_milestones,
                        "frames": packed_frames,
                    }
                    if curate:
                        item_entry["curated"] = True
                        item_entry["full_frame_count"] = full_count
                    items.append(item_entry)

        settled_indices = _pick_settled_indices(
            frame_table,
            window_ranges,
            probe_init_pts=probe_init_pts,
            window_pts_ranges=window_pts_ranges,
        )
        if settled_indices:
            vis_dir = os.path.join(run_abs, "slices", case_id, "visual")
            if skip_extract:
                vis_paths = [os.path.join(vis_dir, f"frame_{k + 1:05d}.png") for k in settled_indices]
            else:
                vis_paths = _extract_selected_indices_sparse(video_path, vis_dir, settled_indices)
            vis_meta = [
                {
                    "path": vis_paths[offset],
                    "filename": os.path.basename(vis_paths[offset]),
                    "coded_index": k,
                    "pts_sec": round(float(frame_table[k]["pts_sec"]), 6),
                    "pict_type": frame_table[k]["pict_type"],
                }
                for offset, k in enumerate(settled_indices)
            ]
            items.append(
                {
                    "item_id": f"{case_id}:visual_settled",
                    "case_id": case_id,
                    "check_type": "visual_check",
                    "frame_count": len(vis_meta),
                    "frames": vis_meta,
                }
            )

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
        "scheduling": {
            "target_frames_per_job": target_frames_per_job,
            "max_cases_per_job": max_cases_per_job,
            "heavy_window_frames": heavy_window_frames,
            "hard_max_frames_per_window": hard_max_frames_per_window,
            "overlap_frames": overlap_frames,
        },
        "jobs": jobs,
    }

    plan_path = os.path.join(run_abs, "audit_plan.json")
    with open(plan_path, "w", encoding="utf-8") as fh:
        json.dump(plan, fh, indent=2)
        fh.write("\n")

    curated_path: str | None = None
    if curate:
        curated_path = os.path.join(run_abs, "curated_audit_frames.json")
        with open(curated_path, "w", encoding="utf-8") as fh:
            json.dump(curated_manifest, fh, indent=2)
            fh.write("\n")

    return {
        "audit_plan_path": plan_path,
        "curated_audit_frames_path": curated_path,
        "curated": curate,
        "session_id": plan["session_id"],
        "run_index": plan["run_index"],
        "case_count": plan["case_count"],
        "job_count": plan["job_count"],
        "continuity_job_count": plan["continuity_job_count"],
        "visual_job_count": plan["visual_job_count"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read a run-N directory, round probe intervals onto I/P/B coded frames, and emit audit_plan.json."
    )
    parser.add_argument("--run-dir", required=True, help="Path to `.auto-refine/runs/<session_id>/run-<N>`.")
    parser.add_argument("--target-frames-per-job", type=int, default=80)
    parser.add_argument("--max-cases-per-job", type=int, default=10)
    parser.add_argument("--heavy-window-frames", type=int, default=40)
    parser.add_argument("--hard-max-frames-per-window", type=int, default=120)
    parser.add_argument("--overlap-frames", type=int, default=2)
    parser.add_argument(
        "--curate",
        action="store_true",
        help="Pack high-signal curated subsets into audit_plan.json while preserving full slices on disk.",
    )
    args = parser.parse_args()

    summary = prepare_audit_jobs(
        run_dir=args.run_dir,
        target_frames_per_job=args.target_frames_per_job,
        max_cases_per_job=args.max_cases_per_job,
        heavy_window_frames=args.heavy_window_frames,
        hard_max_frames_per_window=args.hard_max_frames_per_window,
        overlap_frames=args.overlap_frames,
        curate=args.curate,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
