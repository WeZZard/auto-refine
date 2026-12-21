"""VFR/CFR/hybrid presentation-timestamp timeline segmentation and UI-log event mapping."""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

from _autorefine.capture.frame_table import (
    compute_frame_diffs,
    extract_raw_frames,
    probe_video_dimensions,
    read_decoded_frame_table,
    read_packet_pts,
)


def _pick_triple(pts: list[float], start_idx: int, end_idx: int, diffs: list[float] | None) -> list[str]:
    lo = max(1, start_idx)
    hi = min(len(pts), end_idx)
    if hi - lo + 1 < 3:
        center = max(2, min(len(pts) - 1, lo)) if len(pts) >= 3 else lo
    elif diffs and len(diffs) == len(pts):
        peak = max(range(lo + 1, hi), key=lambda idx: diffs[idx - 1])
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
        if n - m_start + 1 >= min_burst_len:
            bursts.append(_make_burst(pts, m_start, n, diffs, "cfr_pixel_burst"))

    return holds, bursts


def analyze_timeline(
    raw_pts: list[float],
    diffs: list[float] | None = None,
    min_hold_sec: float = 0.35,
    burst_max_dt_sec: float = 0.12,
    min_burst_len: int = 5,
) -> dict[str, Any]:
    """Analyze sorted presentation timestamps and optional frame L1 pixel diffs."""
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
    vfr_holds, vfr_bursts = _detect_vfr_holds_and_bursts(pts, diffs, min_hold_sec, burst_max_dt_sec, min_burst_len)

    if has_diffs:
        assert diffs is not None
        cfr_holds, cfr_bursts = _detect_cfr_holds_and_bursts(pts, diffs, min_hold_sec, min_burst_len)
        if cfr_holds:
            disjoint_vfr = [
                vh
                for vh in vfr_holds
                if not any(ch["start_pts_sec"] <= vh["pts_sec"] <= ch["end_pts_sec"] for ch in cfr_holds)
            ]
            if disjoint_vfr:
                capture_mode = "hybrid"
                holds = sorted(cfr_holds + disjoint_vfr, key=lambda item: int(item["frame_index"]))
            else:
                capture_mode = "cfr"
                holds = cfr_holds
            bursts = cfr_bursts
        elif vfr_holds:
            capture_mode, holds, bursts = "vfr", vfr_holds, vfr_bursts
        else:
            capture_mode, holds, bursts = "cfr", [], cfr_bursts
    else:
        capture_mode, holds, bursts = "vfr", vfr_holds, vfr_bursts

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
    raw_events = [
        (float(m.group(1)), m.group(2).strip())
        for line in log_text.splitlines()
        if (m := pattern.match(line)) is not None
    ]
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
        idx = max(1, min(sum(1 for p in sorted_pts if p <= target_pts), n))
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


def extract_and_analyze_video(
    video: str,
    out_dir: str,
    *,
    test_log: str | None = None,
    min_hold: float = 0.35,
    skip_pixel_diff: bool = False,
    log_regex: str = r"^\s*t\s*=\s*([0-9]+(?:\.[0-9]+)?)s\s+(.*)",
    log_align: str = "tail",
) -> dict[str, Any]:
    """Run full single-video passthrough extraction, PTS analysis, and `frame_map.json` generation."""
    raw_dir = os.path.join(out_dir, "raw")
    os.makedirs(out_dir, exist_ok=True)
    extracted = extract_raw_frames(video, raw_dir)
    raw_pts = read_packet_pts(video)

    with open(os.path.join(out_dir, "pts.txt"), "w", encoding="utf-8") as fh:
        for p in raw_pts:
            fh.write(f"{p}\n")

    diffs: list[float] | None = None
    if not skip_pixel_diff and extracted > 1:
        w, h = probe_video_dimensions(video)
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

    analysis = analyze_timeline(aligned_pts, diffs=diffs, min_hold_sec=min_hold)
    sorted_pts = analysis.pop("sorted_pts")

    try:
        decoded_table = read_decoded_frame_table(video)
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
    if test_log and os.path.exists(test_log):
        with open(test_log, "r", encoding="utf-8", errors="replace") as fh:
            event_map = map_events_to_frames(sorted_pts, fh.read(), event_regex=log_regex, align_mode=log_align)

    payload: dict[str, Any] = {
        "video": os.path.abspath(video),
        "raw_frame_files": extracted,
        "pts_packets": len(raw_pts),
        **analysis,
        "frames": frames_meta,
        "event_map": event_map,
    }
    if alignment_warning:
        payload["pts_alignment_warning"] = alignment_warning

    map_path = os.path.join(out_dir, "frame_map.json")
    with open(map_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")

    return {
        "capture_mode": analysis["capture_mode"],
        "raw_frame_files": extracted,
        "pts_packets": len(raw_pts),
        "holds": len(analysis["holds"]),
        "motion_bursts": len(analysis["motion_bursts"]),
        "frame_map": map_path,
    }
