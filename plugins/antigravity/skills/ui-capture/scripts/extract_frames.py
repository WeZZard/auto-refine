#!/usr/bin/env python3
"""
Hybrid native-FPS frame extractor and timeline analyzer.

Extracts passthrough decoded frames (`-fps_mode passthrough`), reads `ffprobe`
packet presentation timestamps (`pts_time`), computes fast downscaled L1 pixel
differences across consecutive frames, and supports:
  - VFR recordings (e.g., mobile simulators emitting large PTS gaps on idle screens),
  - CFR recordings (e.g., Playwright/desktop/OBS emitting fixed ~16.6ms frames),
  - Hybrid captures containing both pixel-quiet plateaus and PTS stalls.

Sorts H.264/HEVC B-frame decode-order PTS values before detecting settled hold
plateaus, 3-frame consecutive motion burst triples, and UI-log event alignments.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import re
import shutil
import subprocess
import sys
from typing import Any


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
    """
    Read ordered 1-to-1 decoded frame metadata (`index`, `pts_sec`, `pict_type`)
    using `ffprobe` (`frame=pts_time,pict_type`) so every index maps directly
    to an actual coded I/P/B frame without heuristic best-effort fallbacks.
    """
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
        table.append(
            {
                "index": len(table),
                "pts_sec": float(pts_tok),
                "pict_type": ptype,
            }
        )
    return table


def link_or_copy_file(src_path: str, dst_path: str) -> None:
    """
    Create a POSIX hard link (`os.link`) so hold frames appear as regular files
    with zero extra disk bytes; fall back to `shutil.copy2` only on `OSError`.
    """
    if os.path.exists(dst_path) or os.path.islink(dst_path):
        os.remove(dst_path)
    try:
        os.link(src_path, dst_path)
    except OSError:
        shutil.copy2(src_path, dst_path)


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
    """
    Plan an ordered sequence of 0-based fixed-FPS grid slots `[start_frame_idx .. end_frame_idx]`
    mapped to actual decoded I/P/B coded frames without time resampling.
    """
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


def extract_fixed_fps_window_slice(
    video_path: str,
    out_dir: str,
    frame_table: list[dict[str, Any]],
    start_frame_idx: int,
    end_frame_idx: int,
    fps: float,
) -> list[dict[str, Any]]:
    """
    Extract unique decoded coded frames needed for 0-based fixed-FPS grid slots
    `[start_frame_idx .. end_frame_idx]` into `out_dir/frame_<n:05d>.png`, using
    POSIX hard links (falling back to `shutil.copy2` on `OSError`) for repeated slots.
    """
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
    min_coded = min(coded_indices)
    max_coded = max(coded_indices)
    coded_dir = os.path.join(out_dir, "_coded")
    coded_paths = extract_frame_slice(video_path, coded_dir, min_coded, max_coded)
    coded_by_idx = {min_coded + i: coded_paths[i] for i in range(len(coded_paths))}

    placed_first_by_idx: dict[int, str] = {}
    frames_meta: list[dict[str, Any]] = []
    for entry in planned:
        coded_idx = int(entry["coded_index"])
        filename = str(entry["filename"])
        dst_path = os.path.join(out_dir, filename)
        if coded_idx not in placed_first_by_idx:
            os.replace(coded_by_idx[coded_idx], dst_path)
            placed_first_by_idx[coded_idx] = dst_path
        else:
            link_or_copy_file(placed_first_by_idx[coded_idx], dst_path)

        frames_meta.append(
            {
                "path": dst_path,
                **entry,
            }
        )

    shutil.rmtree(coded_dir, ignore_errors=True)
    return frames_meta


def extract_coded_frame_set(
    video_path: str,
    out_dir: str,
    coded_indices: list[int] | set[int],
) -> dict[int, str]:
    """
    Decode an arbitrary set of 0-based coded frame indices in a single `ffmpeg`
    pass with `setpts=N` and return `{coded_index: extracted_png_path}`.
    """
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

    select_expr = "+".join(
        f"eq(n\\,{a})" if a == b else f"between(n\\,{a}\\,{b})"
        for a, b in runs
    )
    vf_expr = f"select='{select_expr}',setpts=N"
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
            vf_expr,
            "-fps_mode",
            "passthrough",
            "-start_number",
            "1",
            pattern,
        ]
    )
    extracted = sorted(
        f for f in os.listdir(out_dir) if f.startswith("pool_") and f.endswith(".png")
    )
    if len(extracted) != len(sorted_idx):
        raise RuntimeError(
            f"Coded frame pool count mismatch for {video_path}: "
            f"expected {len(sorted_idx)}, got {len(extracted)}"
        )
    return {coded_idx: os.path.join(out_dir, extracted[pos]) for pos, coded_idx in enumerate(sorted_idx)}


def extract_frame_slice(
    video_path: str,
    out_dir: str,
    start_idx: int,
    end_idx: int,
) -> list[str]:
    """
    Extract exact coded frames `[start_idx .. end_idx]` (0-based inclusive)
    1-to-1 into `out_dir/frame_<N+1:05d>.png` with zero time resampling.
    """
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
    extracted = sorted(
        f for f in os.listdir(out_dir) if f.startswith("frame_") and f.endswith(".png")
    )
    if len(extracted) != expected_count:
        raise RuntimeError(
            f"Slice extraction count mismatch for [{start_idx}..{end_idx}] in {video_path}: "
            f"expected {expected_count}, got {len(extracted)}"
        )
    return [os.path.join(out_dir, fn) for fn in extracted]


def extract_raw_frames(video_path: str, raw_dir: str) -> int:
    """Decode all video frames with passthrough timestamps into `raw_dir`."""
    if os.path.exists(raw_dir):
        shutil.rmtree(raw_dir)
    os.makedirs(raw_dir, exist_ok=True)
    pattern = os.path.join(raw_dir, "frame_%05d.png")
    subprocess.check_call(
        ["ffmpeg", "-y", "-v", "error", "-i", video_path, "-fps_mode", "passthrough", pattern]
    )
    frames = [f for f in os.listdir(raw_dir) if f.startswith("frame_") and f.endswith(".png")]
    return len(frames)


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
        print(
            f"warning: skipped {skipped_na} non-numeric/N/A packet pts_time entries in {video_path}",
            file=sys.stderr,
        )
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


def _pick_triple(pts: list[float], start_idx: int, end_idx: int, diffs: list[float] | None) -> list[str]:
    """Pick 3 consecutive 1-based frames centered on peak diff (or midpoint)."""
    lo = max(1, start_idx)
    hi = min(len(pts), end_idx)
    if hi - lo + 1 < 3:
        center = max(2, min(len(pts) - 1, lo)) if len(pts) >= 3 else lo
    elif diffs and len(diffs) == len(pts):
        inner_lo = lo + 1
        inner_hi = hi - 1
        peak = max(range(inner_lo, inner_hi + 1), key=lambda idx: diffs[idx - 1])
        center = max(2, min(len(pts) - 1, peak))
    else:
        center = max(2, min(len(pts) - 1, (lo + hi) // 2))
    triple = [center - 1, center, center + 1] if len(pts) >= 3 else list(range(1, len(pts) + 1))
    return [f"frame_{idx:05d}.png" for idx in triple]


def _make_burst(
    pts: list[float],
    start_frame: int,
    end_frame: int,
    diffs: list[float] | None,
    source: str,
) -> dict[str, Any]:
    return {
        "start_frame": start_frame,
        "end_frame": end_frame,
        "length": end_frame - start_frame + 1,
        "start_pts_sec": round(pts[start_frame - 1], 4),
        "end_pts_sec": round(pts[end_frame - 1], 4),
        "sample_triple": _pick_triple(pts, start_frame, end_frame, diffs),
        "source": source,
    }


def _detect_vfr_holds_and_bursts(
    pts: list[float],
    diffs: list[float] | None,
    min_hold_sec: float,
    burst_max_dt_sec: float,
    min_burst_len: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    n = len(pts)
    holds: list[dict[str, Any]] = []
    bursts: list[dict[str, Any]] = []

    for i in range(1, n):
        dt = pts[i] - pts[i - 1]
        if dt >= min_hold_sec:
            holds.append(
                {
                    "frame_index": i,
                    "frame_file": f"frame_{i:05d}.png",
                    "pts_sec": round(pts[i - 1], 4),
                    "hold_sec": round(dt, 4),
                    "source": "pts_gap",
                }
            )

    cur: list[int] = []
    for i in range(1, n):
        dt = pts[i] - pts[i - 1]
        if dt < burst_max_dt_sec:
            if not cur:
                cur.append(i)
            cur.append(i + 1)
        else:
            if len(cur) >= min_burst_len:
                bursts.append(_make_burst(pts, cur[0], cur[-1], diffs, "pts_burst"))
            cur = []
    if len(cur) >= min_burst_len:
        bursts.append(_make_burst(pts, cur[0], cur[-1], diffs, "pts_burst"))

    return holds, bursts


def _detect_cfr_holds_and_bursts(
    pts: list[float],
    diffs: list[float],
    min_hold_sec: float,
    min_burst_len: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    n = len(pts)
    p25 = sorted(diffs)[n // 4]
    threshold = max(0.35, min(1.2, p25 * 3.0))

    holds: list[dict[str, Any]] = []
    q_start: int | None = None

    def flush_hold(end_idx: int) -> None:
        assert q_start is not None
        span = pts[end_idx - 1] - pts[q_start - 1]
        if span >= min_hold_sec and end_idx >= q_start:
            mid = (q_start + end_idx) // 2
            holds.append(
                {
                    "frame_index": mid,
                    "frame_file": f"frame_{mid:05d}.png",
                    "pts_sec": round(pts[mid - 1], 4),
                    "hold_sec": round(span, 4),
                    "start_pts_sec": round(pts[q_start - 1], 4),
                    "end_pts_sec": round(pts[end_idx - 1], 4),
                    "source": "cfr_pixel_quiet",
                }
            )

    for idx1 in range(1, n + 1):
        is_quiet = diffs[idx1 - 1] < threshold
        if is_quiet and q_start is None:
            q_start = idx1
        elif not is_quiet and q_start is not None:
            flush_hold(idx1 - 1)
            q_start = None
    if q_start is not None:
        flush_hold(n)

    bursts: list[dict[str, Any]] = []
    m_start: int | None = None
    for idx1 in range(1, n + 1):
        is_active = diffs[idx1 - 1] >= threshold
        if is_active and m_start is None:
            m_start = max(1, idx1 - 1)
        elif not is_active and m_start is not None:
            m_end = max(m_start, idx1 - 1)
            if m_end - m_start + 1 >= min_burst_len:
                bursts.append(_make_burst(pts, m_start, m_end, diffs, "cfr_pixel_burst"))
            m_start = None
    if m_start is not None:
        m_end = n
        if m_end - m_start + 1 >= min_burst_len:
            bursts.append(_make_burst(pts, m_start, m_end, diffs, "cfr_pixel_burst"))

    return holds, bursts


def analyze_timeline(
    raw_pts: list[float],
    diffs: list[float] | None = None,
    min_hold_sec: float = 0.35,
    burst_max_dt_sec: float = 0.12,
    min_burst_len: int = 5,
) -> dict[str, Any]:
    """
    Analyze sorted presentation timestamps and optional frame L1 pixel diffs.

    Prefers pixel-diff segmentation when multi-frame quiet plateaus exist,
    merges disjoint PTS-gap holds as `hybrid` when present, and falls back
    to pure `vfr` when diffs are absent or holds exist only as PTS gaps.
    """
    pts = sorted(raw_pts)
    n = len(pts)
    if n == 0:
        return {
            "capture_mode": "empty",
            "frame_count": 0,
            "duration_pts_sec": 0.0,
            "sorted_pts": [],
            "holds": [],
            "motion_bursts": [],
        }

    has_diffs = diffs is not None and len(diffs) == n and max(diffs, default=0.0) > 0.0
    vfr_holds, vfr_bursts = _detect_vfr_holds_and_bursts(
        pts, diffs, min_hold_sec, burst_max_dt_sec, min_burst_len
    )

    if has_diffs:
        assert diffs is not None
        cfr_holds, cfr_bursts = _detect_cfr_holds_and_bursts(pts, diffs, min_hold_sec, min_burst_len)
        if cfr_holds:
            disjoint_vfr = [
                vh
                for vh in vfr_holds
                if not any(
                    ch["start_pts_sec"] <= vh["pts_sec"] <= ch["end_pts_sec"]
                    for ch in cfr_holds
                )
            ]
            if disjoint_vfr:
                capture_mode = "hybrid"
                merged_holds = sorted(
                    cfr_holds + disjoint_vfr, key=lambda item: int(item["frame_index"])
                )
            else:
                capture_mode = "cfr"
                merged_holds = cfr_holds
            holds = merged_holds
            bursts = cfr_bursts
        elif vfr_holds:
            capture_mode = "vfr"
            holds = vfr_holds
            bursts = vfr_bursts
        else:
            capture_mode = "cfr"
            holds = []
            bursts = cfr_bursts
    else:
        capture_mode = "vfr"
        holds = vfr_holds
        bursts = vfr_bursts

    return {
        "capture_mode": capture_mode,
        "frame_count": n,
        "duration_pts_sec": round(pts[-1] - pts[0], 4),
        "sorted_pts": pts,
        "holds": holds,
        "motion_bursts": bursts,
    }


def analyze_pts(
    raw_pts: list[float],
    min_hold_sec: float = 0.35,
    burst_max_dt_sec: float = 0.12,
    min_burst_len: int = 5,
) -> dict[str, Any]:
    """Convenience wrapper preserving PTS-only callers."""
    return analyze_timeline(
        raw_pts,
        diffs=None,
        min_hold_sec=min_hold_sec,
        burst_max_dt_sec=burst_max_dt_sec,
        min_burst_len=min_burst_len,
    )


def map_events_to_frames(
    sorted_pts: list[float],
    log_text: str,
    event_regex: str = r"^\s*t\s*=\s*([0-9]+(?:\.[0-9]+)?)s\s+(.*)",
    align_mode: str = "tail",
) -> dict[str, Any]:
    """Map UI test log timestamps to decoded frame numbers via tail or head alignment."""
    if not sorted_pts:
        return {"max_log_sec": 0.0, "est_offset_sec": 0.0, "align_mode": align_mode, "events": []}

    pattern = re.compile(event_regex)
    raw_events: list[tuple[float, str]] = []
    for line in log_text.splitlines():
        m = pattern.match(line)
        if not m:
            continue
        t_val = float(m.group(1))
        msg = m.group(2).strip()
        raw_events.append((t_val, msg))

    if not raw_events:
        return {"max_log_sec": 0.0, "est_offset_sec": 0.0, "align_mode": align_mode, "events": []}

    min_t = min(t for t, _ in raw_events)
    max_t = max(t for t, _ in raw_events)
    if align_mode == "head":
        offset = sorted_pts[0] - min_t
    elif align_mode == "tail":
        offset = sorted_pts[-1] - max_t
    else:
        raise ValueError(f"Unsupported align_mode: {align_mode}")

    mapped: list[dict[str, Any]] = []
    n = len(sorted_pts)
    for t_val, msg in raw_events:
        target_pts = t_val + offset
        idx = sum(1 for p in sorted_pts if p <= target_pts)
        idx = max(1, min(idx, n))
        mapped.append(
            {
                "log_sec": round(t_val, 3),
                "est_pts_sec": round(target_pts, 3),
                "frame_index": idx,
                "frame_file": f"frame_{idx:05d}.png",
                "event": msg[:120],
            }
        )

    return {
        "max_log_sec": round(max_t, 4),
        "est_offset_sec": round(offset, 4),
        "align_mode": align_mode,
        "events": mapped,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Extract passthrough PNGs and build a hybrid VFR/CFR sorted-PTS frame map."
    )
    parser.add_argument("video", help="Path to recorded video file (e.g. video.mp4).")
    parser.add_argument("out_dir", help="Output frames directory (writes raw/ and frame_map.json).")
    parser.add_argument("--test-log", default=None, help="Optional UI test log file for event mapping.")
    parser.add_argument("--min-hold", type=float, default=0.35, help="Minimum hold plateau duration (sec).")
    parser.add_argument(
        "--skip-pixel-diff",
        action="store_true",
        help="Skip downscaled RGB pixel-diff pass (use PTS intervals only).",
    )
    parser.add_argument(
        "--log-regex",
        default=r"^\s*t\s*=\s*([0-9]+(?:\.[0-9]+)?)s\s+(.*)",
        help="Regex with group(1)=seconds and group(2)=message.",
    )
    parser.add_argument(
        "--log-align",
        choices=["tail", "head"],
        default="tail",
        help="Align UI log timestamps against final frame (tail) or first frame (head).",
    )
    args = parser.parse_args()
    # Test-time work runs through the machine-global `test` queue (AR-14).
    import work_queue  # noqa: E402
    work_queue.ensure_queued(label=f"extract_frames {os.path.basename(args.video)}")

    raw_dir = os.path.join(args.out_dir, "raw")
    os.makedirs(args.out_dir, exist_ok=True)
    extracted = extract_raw_frames(args.video, raw_dir)
    raw_pts = read_packet_pts(args.video)

    with open(os.path.join(args.out_dir, "pts.txt"), "w", encoding="utf-8") as fh:
        for p in raw_pts:
            fh.write(f"{p}\n")

    diffs: list[float] | None = None
    if not args.skip_pixel_diff and extracted > 1:
        w, h = probe_video_dimensions(args.video)
        diffs = compute_frame_diffs(raw_dir, extracted, w, h)

    alignment_warning: str | None = None
    aligned_pts = sorted(raw_pts)
    if aligned_pts and extracted > 0 and len(aligned_pts) != extracted:
        limit = min(len(aligned_pts), extracted)
        alignment_warning = (
            f"Packet count ({len(aligned_pts)}) differed from extracted frames ({extracted}); "
            f"aligned timeline to {limit} frames."
        )
        aligned_pts = aligned_pts[:limit]
        if diffs is not None:
            diffs = diffs[:limit]

    analysis = analyze_timeline(aligned_pts, diffs=diffs, min_hold_sec=args.min_hold)
    sorted_pts = analysis.pop("sorted_pts")

    try:
        decoded_table = read_decoded_frame_table(args.video)
    except (OSError, subprocess.SubprocessError, ValueError):
        decoded_table = []
    sorted_decoded = sorted(decoded_table, key=lambda r: float(r.get("pts_sec") or 0.0)) if decoded_table else []
    frames_meta: list[dict[str, Any]] = []
    for pos, pts_val in enumerate(sorted_pts):
        f_num = pos + 1
        row_dec = sorted_decoded[pos] if pos < len(sorted_decoded) else {}
        entry: dict[str, Any] = {
            "frame_index": f_num,
            "filename": f"frame_{f_num:05d}.png",
            "coded_index": int(row_dec.get("index", pos)),
            "pts_sec": round(float(pts_val), 6),
            "pict_type": str(row_dec.get("pict_type", "?")),
        }
        if diffs is not None and pos < len(diffs):
            entry["diff_l1"] = round(float(diffs[pos]), 4)
        frames_meta.append(entry)

    event_map = None
    if args.test_log and os.path.exists(args.test_log):
        with open(args.test_log, "r", encoding="utf-8", errors="replace") as fh:
            event_map = map_events_to_frames(
                sorted_pts, fh.read(), event_regex=args.log_regex, align_mode=args.log_align
            )

    payload: dict[str, Any] = {
        "video": os.path.abspath(args.video),
        "raw_frame_files": extracted,
        "pts_packets": len(raw_pts),
        **analysis,
        "frames": frames_meta,
        "event_map": event_map,
    }
    if alignment_warning:
        payload["pts_alignment_warning"] = alignment_warning

    map_path = os.path.join(args.out_dir, "frame_map.json")
    with open(map_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")

    print(
        json.dumps(
            {
                "capture_mode": analysis["capture_mode"],
                "raw_frame_files": extracted,
                "pts_packets": len(raw_pts),
                "holds": len(analysis["holds"]),
                "motion_bursts": len(analysis["motion_bursts"]),
                "frame_map": map_path,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
