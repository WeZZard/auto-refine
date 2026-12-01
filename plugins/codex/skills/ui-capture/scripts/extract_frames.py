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
import json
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


def read_stream_nominal_fps(video_path: str, max_fps: float = 60.0) -> float:
    """
    Read the video stream's nominal container cadence (`r_frame_rate`) capped at
    `max_fps` so 600/1 VFR Simulator recordings expand holds at `max_fps` (60 fps)
    while 30/1 CFR recordings keep their native 30 fps cadence.
    """
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=r_frame_rate",
            "-of",
            "json",
            video_path,
        ],
        text=True,
    )
    streams = json.loads(out).get("streams") or []
    if streams:
        rate_str = str(streams[0].get("r_frame_rate") or "").strip()
        if "/" in rate_str:
            num_s, den_s = rate_str.split("/", 1)
            den = float(den_s)
            if den > 0.0:
                fps = float(num_s) / den
                if fps > 0.0:
                    return min(float(max_fps), fps)
        elif rate_str:
            fps = float(rate_str)
            if fps > 0.0:
                return min(float(max_fps), fps)
    return float(max_fps)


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


def plan_vfr_window_frames(
    frame_table: list[dict[str, Any]],
    start_idx: int,
    end_idx: int,
    target_start_pts: float,
    target_end_pts: float,
    nominal_fps: float = 60.0,
) -> list[dict[str, Any]]:
    """
    Plan an ordered sequence of coded frames plus uniform-cadence hold repeats
    bounded strictly to `[target_start_pts, target_end_pts]`.
    """
    if end_idx < start_idx:
        raise ValueError(f"end_idx ({end_idx}) must be >= start_idx ({start_idx})")
    fps = float(nominal_fps) if nominal_fps > 0.0 else 60.0
    step = 1.0 / fps
    max_holds_per_gap = max(1, int(round(fps * 10.0)))
    planned: list[dict[str, Any]] = []
    prev_t = float(target_start_pts)

    for k in range(start_idx, end_idx + 1):
        raw_t = float(frame_table[k]["pts_sec"])
        cur_t = max(raw_t, float(target_start_pts)) if k == start_idx else max(prev_t, raw_t)
        prev_t = cur_t
        ptype = str(frame_table[k]["pict_type"])
        planned.append(
            {
                "coded_index": k,
                "pts_sec": round(raw_t, 6),
                "display_pts_sec": round(cur_t, 6),
                "pict_type": ptype,
                "is_hold_frame": False,
            }
        )

        if k < end_idx:
            next_t = max(cur_t, float(frame_table[k + 1]["pts_sec"]))
        else:
            next_t = max(cur_t, float(target_end_pts))

        dt = next_t - cur_t
        if dt > 1.5 * step:
            hold_count = min(max_holds_per_gap, max(0, int(round(dt * fps)) - 1))
            for h in range(1, hold_count + 1):
                planned.append(
                    {
                        "coded_index": k,
                        "pts_sec": round(cur_t + h * step, 6),
                        "display_pts_sec": round(cur_t + h * step, 6),
                        "pict_type": ptype,
                        "is_hold_frame": True,
                    }
                )
    return planned


def extract_vfr_window_slice(
    video_path: str,
    out_dir: str,
    frame_table: list[dict[str, Any]],
    start_idx: int,
    end_idx: int,
    target_start_pts: float,
    target_end_pts: float,
    nominal_fps: float | None = None,
) -> list[dict[str, Any]]:
    """
    Extract real coded frames `[start_idx .. end_idx]` into `out_dir`, expanding
    multi-tick VFR holds within `[target_start_pts, target_end_pts]` at nominal
    cadence via POSIX hard links (falling back to `shutil.copy2` on `OSError`).
    """
    fps = float(nominal_fps) if nominal_fps is not None else read_stream_nominal_fps(video_path, max_fps=60.0)
    planned = plan_vfr_window_frames(
        frame_table=frame_table,
        start_idx=start_idx,
        end_idx=end_idx,
        target_start_pts=target_start_pts,
        target_end_pts=target_end_pts,
        nominal_fps=fps,
    )

    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    coded_dir = os.path.join(out_dir, "_coded")
    coded_paths = extract_frame_slice(video_path, coded_dir, start_idx, end_idx)
    coded_by_idx = {start_idx + i: coded_paths[i] for i in range(len(coded_paths))}

    placed_first_by_idx: dict[int, str] = {}
    frames_meta: list[dict[str, Any]] = []
    for offset, entry in enumerate(planned):
        coded_idx = int(entry["coded_index"])
        filename = f"frame_{start_idx + 1 + offset:05d}.png"
        dst_path = os.path.join(out_dir, filename)
        if coded_idx not in placed_first_by_idx:
            os.replace(coded_by_idx[coded_idx], dst_path)
            placed_first_by_idx[coded_idx] = dst_path
        else:
            link_or_copy_file(placed_first_by_idx[coded_idx], dst_path)

        frames_meta.append(
            {
                "path": dst_path,
                "filename": filename,
                "coded_index": coded_idx,
                "pts_sec": float(entry["pts_sec"]),
                "display_pts_sec": float(entry["display_pts_sec"]),
                "pict_type": str(entry["pict_type"]),
                "is_hold_frame": bool(entry["is_hold_frame"]),
            }
        )

    shutil.rmtree(coded_dir, ignore_errors=True)
    return frames_meta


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
    vf_expr = f"select='between(n\\,{start_idx}\\,{end_idx})',setpts=N/25/TB"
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
