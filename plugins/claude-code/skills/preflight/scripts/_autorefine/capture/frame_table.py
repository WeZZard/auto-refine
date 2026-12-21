"""Decoded video frame tables, fixed-FPS grid mapping, coded-frame pools, and pixel-diff streams."""

from __future__ import annotations

import bisect
import json
import math
import os
import shutil
import subprocess
import sys
from typing import Any

from _autorefine.common import link_or_copy_file


def probe_video_dimensions(video_path: str) -> tuple[int, int]:
    """Read primary video stream width and height via ffprobe."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "json",
            video_path,
        ],
        text=True,
    )
    streams = json.loads(out).get("streams") or []
    if not streams:
        return (1080, 1920)
    return (int(streams[0].get("width") or 1080), int(streams[0].get("height") or 1920))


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


def extract_raw_frames(video_path: str, raw_dir: str) -> int:
    """Decode all video frames with passthrough timestamps into `raw_dir`."""
    if os.path.exists(raw_dir):
        shutil.rmtree(raw_dir)
    os.makedirs(raw_dir, exist_ok=True)
    pattern = os.path.join(raw_dir, "frame_%05d.png")
    subprocess.check_call(["ffmpeg", "-y", "-v", "error", "-i", video_path, "-fps_mode", "passthrough", pattern])
    return len([f for f in os.listdir(raw_dir) if f.startswith("frame_") and f.endswith(".png")])


def read_packet_pts(video_path: str) -> list[float]:
    """Read packet presentation timestamps (`pts_time`) from video stream."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time",
            "-of",
            "csv=p=0",
            video_path,
        ],
        text=True,
    )
    pts: list[float] = []
    skipped_na = 0
    for line in out.splitlines():
        token = line.strip()
        if not token:
            continue
        if token.upper() == "N/A":
            skipped_na += 1
            continue
        try:
            pts.append(float(token))
        except ValueError:
            skipped_na += 1
    if skipped_na:
        print(f"warning: skipped {skipped_na} non-numeric/N/A packet pts_time entries in {video_path}", file=sys.stderr)
    return pts


def compute_frame_diffs(raw_dir: str, num_frames: int, probe_w: int, probe_h: int) -> list[float]:
    """Compute per-frame sampled L1 RGB differences using downscaled raw frames."""
    if num_frames <= 1:
        return [0.0] * num_frames
    scale_w = 160
    scale_h = max(90, int(round(probe_h * (scale_w / max(1, probe_w)))) & ~1)
    frame_bytes = scale_w * scale_h * 3
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-f",
        "image2",
        "-i",
        os.path.join(raw_dir, "frame_%05d.png"),
        "-vf",
        f"scale={scale_w}:{scale_h}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    diffs: list[float] = [0.0]
    prev = proc.stdout.read(frame_bytes)
    while len(prev) == frame_bytes:
        curr = proc.stdout.read(frame_bytes)
        if len(curr) != frame_bytes:
            break
        sample_count = frame_bytes // 4
        total = sum(abs(a - b) for a, b in zip(prev[::4], curr[::4]))
        diffs.append(total / max(1, sample_count))
        prev = curr
    stderr_text = proc.stderr.read().decode("utf-8", errors="replace").strip()
    ret = proc.wait()
    if ret != 0:
        raise RuntimeError(f"ffmpeg pixel-diff pass failed (exit {ret}): {stderr_text}")
    while len(diffs) < num_frames:
        diffs.append(0.0)
    return diffs[:num_frames]
