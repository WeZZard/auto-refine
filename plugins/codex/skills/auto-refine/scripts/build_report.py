#!/usr/bin/env python3
"""
Self-contained offline Before/After comparison report builder for auto-refine.

Reads `<session_dir>/exploration_map.json`, packages referenced screenshots and
trimmed/stitched side-by-side motion comparison clips under `report/media/`,
and emits:
  - `report/index.html` (100% offline interactive report with Visual Exploration
    Map, dual navigation modes: By Exploration Path & All Fixed Issues, wipe
    slider, side-by-side view, and slow-motion video playback controls)
  - `report/summary.md` (concise Markdown summary with relative media links)
  - `report/manifest.json` (machine-readable inventory of packaged deliverables)
  - optional `.auto-refine/latest-report.html` offline relative redirect
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import exploration_map  # noqa: E402
import report_product_a  # noqa: E402


def _find_repo_root(session_dir: str) -> str:
    """Locate repository root above `.auto-refine/` if present."""
    cur = os.path.abspath(session_dir)
    for _ in range(8):
        if os.path.basename(cur) == ".auto-refine":
            return os.path.dirname(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.abspath(session_dir)


def _resolve_media_path(raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
    """Resolve a media path against absolute, session_dir, or repo_root."""
    if not raw_path or not str(raw_path).strip():
        return None
    cand = str(raw_path).strip()
    if os.path.isabs(cand):
        return cand if os.path.isfile(cand) else None
    for base in (session_dir, repo_root, os.getcwd()):
        joined = os.path.abspath(os.path.join(base, cand))
        if os.path.isfile(joined):
            return joined
    return None


def _copy_image_asset(
    src_path: str | None,
    dst_dir: str,
    stem: str,
) -> str | None:
    """Copy an image file into `dst_dir/<stem><ext>` and return destination path."""
    if not src_path or not os.path.isfile(src_path):
        return None
    os.makedirs(dst_dir, exist_ok=True)
    _, ext = os.path.splitext(src_path)
    ext = ext.lower() if ext else ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = ".png"
    dst_path = os.path.join(dst_dir, f"{stem}{ext}")
    if os.path.abspath(src_path) != os.path.abspath(dst_path):
        shutil.copy2(src_path, dst_path)
    return dst_path


def _probe_video_stream(video_path: str) -> dict[str, Any]:
    """Read width, height, and duration of primary video stream via ffprobe."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,duration",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            video_path,
        ],
        text=True,
    )
    payload = json.loads(out)
    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    if not streams:
        return {"width": 0, "height": 0, "duration": 0.0}
    s0 = streams[0]
    dur_raw = s0.get("duration") or fmt.get("duration") or 0.0
    return {
        "width": int(s0.get("width") or 0),
        "height": int(s0.get("height") or 0),
        "duration": float(dur_raw),
    }


def _trim_or_transcode_clip(
    src_video: str,
    dst_video: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> str:
    """Trim and normalize a clip to browser-compatible H.264 MP4 with even dimensions."""
    os.makedirs(os.path.dirname(dst_video), exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start_sec is not None and start_sec > 0.0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    cmd.extend(["-i", src_video])
    if end_sec is not None and end_sec > 0.0:
        if start_sec is not None and end_sec > start_sec:
            cmd.extend(["-t", f"{end_sec - start_sec:.3f}"])
        elif start_sec is None or start_sec <= 0.0:
            cmd.extend(["-t", f"{end_sec:.3f}"])
    cmd.extend(
        [
            "-an",
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            dst_video,
        ]
    )
    subprocess.check_call(cmd)
    return dst_video


def _stitch_side_by_side(before_mp4: str, after_mp4: str, compare_mp4: str, gap_px: int = 8) -> str:
    """
    Create a synchronized side-by-side comparison MP4 using pure scale + pad + hstack.

    Avoids `drawtext` for maximum ffmpeg portability and pads the shorter clip's
    last frame via `tpad=stop_mode=clone` when durations differ.
    """
    info_b = _probe_video_stream(before_mp4)
    info_a = _probe_video_stream(after_mp4)
    max_h = max(info_b["height"], info_a["height"], 2)
    target_h = min(720, max_h)
    target_h = max(2, target_h - (target_h % 2))

    dur_b = max(0.0, float(info_b["duration"]))
    dur_a = max(0.0, float(info_a["duration"]))

    left_chain = f"[0:v]fps=30,scale=-2:{target_h}"
    right_chain = f"[1:v]fps=30,scale=-2:{target_h}"

    if dur_b > 0.0 and dur_a > 0.0 and abs(dur_b - dur_a) > 0.02:
        if dur_b < dur_a:
            pad_d = (dur_a - dur_b) + 0.25
            left_chain += f",tpad=stop_mode=clone:stop_duration={pad_d:.3f}"
        else:
            pad_d = (dur_b - dur_a) + 0.25
            right_chain += f",tpad=stop_mode=clone:stop_duration={pad_d:.3f}"

    left_chain += f",pad=iw+{gap_px}:ih:0:0:color=#27272a[left]"
    right_chain += "[right]"
    filter_complex = f"{left_chain};{right_chain};[left][right]hstack=inputs=2:shortest=1[outv]"

    os.makedirs(os.path.dirname(compare_mp4), exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        before_mp4,
        "-i",
        after_mp4,
        "-filter_complex",
        filter_complex,
        "-map",
        "[outv]",
        "-an",
        "-r",
        "30",
        "-video_track_timescale",
        "30000",
        "-c:v",
        "libx264",
        "-profile:v",
        "high",
        "-level:v",
        "4.2",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        compare_mp4,
    ]
    subprocess.check_call(cmd)
    return compare_mp4


def _compute_stitched_video_layout(
    before_mp4: str,
    after_mp4: str,
    gap_px: int = 8,
) -> dict[str, float] | None:
    """Compute exact normalized [0..1] Before/After pane offsets and widths for `compare.mp4`."""
    try:
        info_b = _probe_video_stream(before_mp4)
        info_a = _probe_video_stream(after_mp4)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    bw, bh = int(info_b.get("width") or 0), int(info_b.get("height") or 0)
    aw, ah = int(info_a.get("width") or 0), int(info_a.get("height") or 0)
    if bw <= 0 or bh <= 0 or aw <= 0 or ah <= 0:
        return None
    target_h = min(720, max(bh, ah, 2))
    target_h = max(2, target_h - (target_h % 2))
    left_w = max(2, int(round((target_h * bw / bh) / 2.0)) * 2)
    right_w = max(2, int(round((target_h * aw / ah) / 2.0)) * 2)
    total_w = float(left_w + gap_px + right_w)
    if total_w <= 0:
        return None
    return {
        "before_x": 0.0,
        "before_w": round(left_w / total_w, 5),
        "after_x": round((left_w + gap_px) / total_w, 5),
        "after_w": round(right_w / total_w, 5),
    }


def _safe_video_dimensions(video_path: str | None) -> list[int] | None:
    """Return `[width, height]` for a video file when ffprobe is available."""
    if not video_path or not os.path.isfile(video_path) or not shutil.which("ffprobe"):
        return None
    try:
        info = _probe_video_stream(video_path)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    return [w, h] if (w > 0 and h > 0) else None


def _package_snapshot_media(
    snapshot: dict[str, Any] | None,
    dst_dir: str,
    stem: str,
    session_dir: str,
    repo_root: str,
    out_dir: str,
    stitch_videos: bool,
) -> dict[str, Any] | None:
    if not snapshot:
        return None
    frame_src = _resolve_media_path(snapshot.get("overview_frame"), session_dir, repo_root)
    frame_dst = _copy_image_asset(frame_src, dst_dir, stem)
    video_src = _resolve_media_path(snapshot.get("video"), session_dir, repo_root)
    video_dst: str | None = None
    if video_src:
        os.makedirs(dst_dir, exist_ok=True)
        cand = os.path.join(dst_dir, f"{stem}.mp4")
        if stitch_videos and shutil.which("ffmpeg"):
            _trim_or_transcode_clip(video_src, cand)
        else:
            shutil.copy2(video_src, cand)
        video_dst = cand
    frame_dim = _probe_image_dimensions(frame_dst) if frame_dst else None
    return {
        "frame_rel": os.path.relpath(frame_dst, out_dir).replace(os.sep, "/") if frame_dst else None,
        "frame_size": [frame_dim[0], frame_dim[1]] if frame_dim else None,
        "video_rel": os.path.relpath(video_dst, out_dir).replace(os.sep, "/") if video_dst else None,
        "video_size": _safe_video_dimensions(video_dst),
        "note": str(snapshot.get("note") or ""),
        "case_id": str(snapshot.get("case_id") or ""),
        "run_dir": str(snapshot.get("run_dir") or ""),
        "recorded_at": str(snapshot.get("recorded_at") or ""),
    }


def _probe_image_dimensions(path: str) -> tuple[int, int] | None:
    """Return `(width, height)` for PNGs quickly via header or via ffprobe."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as fh:
            header = fh.read(24)
        if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n" and header[12:16] == b"IHDR":
            w, h = struct.unpack(">II", header[16:24])
            if w > 0 and h > 0:
                return (int(w), int(h))
    except OSError:
        pass

    if shutil.which("ffprobe"):
        try:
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
                    path,
                ],
                text=True,
            )
            streams = json.loads(out).get("streams") or []
            if streams:
                w = int(streams[0].get("width") or 0)
                h = int(streams[0].get("height") or 0)
                if w > 0 and h > 0:
                    return (w, h)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return None


def _decode_rgb_grid(img_path: str, w: int, h: int) -> bytes | None:
    """Decode an image into a `w x h` RGB24 buffer via ffmpeg."""
    expected_bytes = w * h * 3
    try:
        raw = subprocess.check_output(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                img_path,
                "-vf",
                f"scale={w}:{h}",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ]
        )
        return raw if len(raw) >= expected_bytes else None
    except (OSError, subprocess.SubprocessError):
        return None


def _frames_visually_differ(before_path: str | None, after_path: str | None) -> bool:
    """Return True when baseline and final entrance images show real content changes."""
    if not before_path or not after_path:
        return False
    if not (os.path.isfile(before_path) and os.path.isfile(after_path)):
        return False
    try:
        if os.path.getsize(before_path) == os.path.getsize(after_path):
            with open(before_path, "rb") as fb, open(after_path, "rb") as fa:
                if fb.read() == fa.read():
                    return False
    except OSError:
        return False

    dim_b = _probe_image_dimensions(before_path)
    dim_a = _probe_image_dimensions(after_path)
    if not dim_b or not dim_a:
        return True
    iw_b, ih_b = dim_b
    iw_a, ih_a = dim_a
    ar_b = iw_b / max(1, ih_b)
    ar_a = iw_a / max(1, ih_a)
    if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
        return True
    if not shutil.which("ffmpeg"):
        return dim_b != dim_a or True

    w = 120
    h = max(32, min(160, int(round(120 * ih_b / max(1, iw_b)))))
    rgb_b = _decode_rgb_grid(before_path, w, h)
    rgb_a = _decode_rgb_grid(after_path, w, h)
    if not rgb_b or not rgb_a:
        return True

    status_rows = max(1, int(h * 0.04))
    status_changed = 0
    body_changed = 0
    for y in range(h):
        row_off = y * w * 3
        for x in range(w):
            idx = row_off + x * 3
            diff = (
                abs(rgb_b[idx] - rgb_a[idx])
                + abs(rgb_b[idx + 1] - rgb_a[idx + 1])
                + abs(rgb_b[idx + 2] - rgb_a[idx + 2])
            )
            if diff > 36:
                if y < status_rows:
                    status_changed += 1
                else:
                    body_changed += 1

    if body_changed == 0:
        return False
    return ((body_changed + status_changed) / float(w * h)) >= 0.005


_KNOWN_DISPLAY_SPECS: dict[tuple[int, int], tuple[str, float, float, str]] = {
    (1320, 2868): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1290, 2796): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1284, 2778): ("iPhone Plus / Pro Max", 458.0, 3.0, "phone"),
    (1260, 2736): ("iPhone Air", 460.0, 3.0, "phone"),
    (1206, 2622): ("iPhone Pro", 460.0, 3.0, "phone"),
    (1179, 2556): ("iPhone", 460.0, 3.0, "phone"),
    (1170, 2532): ("iPhone", 460.0, 3.0, "phone"),
    (1080, 2340): ("iPhone mini", 476.0, 3.0, "phone"),
    (1242, 2688): ("iPhone Max", 458.0, 3.0, "phone"),
    (1125, 2436): ("iPhone X / XS", 458.0, 3.0, "phone"),
    (828, 1792): ("iPhone 11 / XR", 326.0, 2.0, "phone"),
    (750, 1334): ("iPhone SE", 326.0, 2.0, "phone"),
    (2064, 2752): ("iPad Pro 13-inch", 264.0, 2.0, "tablet"),
    (2048, 2732): ("iPad Pro 12.9-inch", 264.0, 2.0, "tablet"),
    (1668, 2420): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1668, 2388): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1640, 2360): ("iPad Air", 264.0, 2.0, "tablet"),
    (1620, 2160): ("iPad", 264.0, 2.0, "tablet"),
    (1488, 2266): ("iPad mini", 326.0, 2.0, "tablet"),
}


def _infer_display_profile_from_dimensions(
    width_px: int,
    height_px: int,
    platform: str = "",
) -> dict[str, Any]:
    """Infer physical screen size and PPI from pixel dimensions and platform."""
    w = max(1, int(width_px))
    h = max(1, int(height_px))
    short_px, long_px = (w, h) if w <= h else (h, w)
    plat_lower = str(platform or "").strip().lower()

    if (short_px, long_px) in _KNOWN_DISPLAY_SPECS:
        name, ppi, scale, form_factor = _KNOWN_DISPLAY_SPECS[(short_px, long_px)]
        source = "pixel_table"
    elif "ios" in plat_lower or "ipados" in plat_lower:
        aspect = long_px / float(max(1, short_px))
        if short_px >= 1400 or aspect < 1.6:
            name, ppi, scale, form_factor = ("iPad", 264.0, 2.0, "tablet")
        elif short_px < 500:
            name, ppi, scale, form_factor = ("iPhone Compact", 163.0, 1.0, "phone")
        else:
            name, ppi, scale, form_factor = ("iPhone", 460.0, 3.0, "phone")
        source = "platform_heuristic"
    else:
        if max(w, h) >= 1600:
            name, ppi, scale, form_factor = ("macOS Display", 220.0, 2.0, "desktop")
        else:
            name, ppi, scale, form_factor = ("Desktop Window", 110.0, 1.0, "desktop")
        source = "platform_heuristic"

    return {
        "device_name": name,
        "width_px": w,
        "height_px": h,
        "scale": scale,
        "ppi": ppi,
        "physical_width_mm": round((w / ppi) * 25.4, 2),
        "physical_height_mm": round((h / ppi) * 25.4, 2),
        "form_factor": form_factor,
        "source": source,
    }


def _resolve_session_display_profile(
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve physical device display metadata from recordings or captured frame sizes."""
    candidate_metas: list[str] = []
    seen_metas: set[str] = set()

    def _collect_from_run_dir(run_dir_raw: str | None) -> None:
        if not run_dir_raw:
            return
        run_abs = run_dir_raw if os.path.isabs(run_dir_raw) else os.path.abspath(os.path.join(session_dir, run_dir_raw))
        cases_dir = os.path.join(run_abs, "cases")
        if not os.path.isdir(cases_dir):
            return
        for entry in sorted(os.listdir(cases_dir)):
            mpath = os.path.join(cases_dir, entry, "recording_meta.json")
            if os.path.isfile(mpath) and mpath not in seen_metas:
                seen_metas.add(mpath)
                candidate_metas.append(mpath)

    for p in raw_map.get("paths", []):
        for key in ("baseline", "final"):
            snap = p.get(key) or {}
            _collect_from_run_dir(snap.get("run_dir"))
        for d in p.get("defects", []):
            for key in ("before", "after"):
                ev = d.get(key) or {}
                _collect_from_run_dir(ev.get("run_dir"))

    if os.path.isdir(session_dir):
        for entry in sorted(os.listdir(session_dir)):
            if entry.startswith("run-"):
                _collect_from_run_dir(os.path.join(session_dir, entry))

    fallback_udid: str | None = None
    for mpath in candidate_metas:
        try:
            with open(mpath, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        disp = meta.get("device_display")
        if isinstance(disp, dict) and disp.get("physical_width_mm") and disp.get("physical_height_mm"):
            return disp
        if not fallback_udid and isinstance(meta.get("udid"), str) and meta["udid"].strip():
            fallback_udid = meta["udid"].strip()

    if fallback_udid:
        try:
            import record_ios_probe  # noqa: E402

            resolved = record_ios_probe.resolve_simulator_display_profile(fallback_udid)
            if resolved is not None:
                return resolved
        except Exception:
            pass

    for p in packaged_paths:
        for key in ("final", "baseline"):
            snap = p.get(key) or {}
            dim = snap.get("frame_size") or snap.get("video_size")
            if isinstance(dim, list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                return _infer_display_profile_from_dimensions(
                    dim[0], dim[1], str(raw_map.get("platform") or "")
                )
        for d in p.get("defects", []):
            for key in ("after", "before"):
                ev = d.get(key) or {}
                dim = ev.get("frame_size") or ev.get("video_size")
                if isinstance(dim, list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                    return _infer_display_profile_from_dimensions(
                        dim[0], dim[1], str(raw_map.get("platform") or "")
                    )
    return None


def _detect_diff_annotations(before_path: str, after_path: str) -> list[dict[str, Any]]:
    """Detect localized pixel-diff bounding boxes between matching Before/After images."""
    if not before_path or not after_path or not shutil.which("ffmpeg"):
        return []
    if not (os.path.isfile(before_path) and os.path.isfile(after_path)):
        return []
    dim_b = _probe_image_dimensions(before_path)
    dim_a = _probe_image_dimensions(after_path)
    if not dim_b or not dim_a:
        return []
    iw_b, ih_b = dim_b
    iw_a, ih_a = dim_a
    ar_b = iw_b / max(1, ih_b)
    ar_a = iw_a / max(1, ih_a)
    if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
        return []

    w = 120
    h = max(32, min(160, int(round(120 * ih_b / max(1, iw_b)))))

    rgb_b = _decode_rgb_grid(before_path, w, h)
    rgb_a = _decode_rgb_grid(after_path, w, h)
    if not rgb_b or not rgb_a:
        return []

    grid = [[0] * w for _ in range(h)]
    for y in range(h):
        row_off = y * w * 3
        for x in range(w):
            idx = row_off + x * 3
            diff = abs(rgb_b[idx] - rgb_a[idx]) + abs(rgb_b[idx + 1] - rgb_a[idx + 1]) + abs(rgb_b[idx + 2] - rgb_a[idx + 2])
            if diff > 48:
                grid[y][x] = 1

    vis = [[False] * w for _ in range(h)]
    candidates: list[tuple[int, float, float, float, float]] = []
    total_cells = float(w * h)
    for y in range(h):
        for x in range(w):
            if not grid[y][x] or vis[y][x]:
                continue
            stack = [(x, y)]
            vis[y][x] = True
            x0 = x1 = x
            y0 = y1 = y
            cnt = 0
            while stack:
                cx, cy = stack.pop()
                cnt += 1
                if cx < x0:
                    x0 = cx
                if cx > x1:
                    x1 = cx
                if cy < y0:
                    y0 = cy
                if cy > y1:
                    y1 = cy
                for dy in range(-3, 4):
                    ny = cy + dy
                    if ny < 0 or ny >= h:
                        continue
                    row = grid[ny]
                    vrow = vis[ny]
                    for dx in range(-3, 4):
                        nx = cx + dx
                        if 0 <= nx < w and row[nx] and not vrow[nx]:
                            vrow[nx] = True
                            stack.append((nx, ny))
            box_area_frac = ((x1 - x0 + 1) * (y1 - y0 + 1)) / total_cells
            if cnt < 8 or box_area_frac > 0.65:
                continue
            pad = 0.015
            nx0 = max(0.0, (x0 / float(w)) - pad)
            ny0 = max(0.0, (y0 / float(h)) - pad)
            nx1 = min(1.0, ((x1 + 1) / float(w)) + pad)
            ny1 = min(1.0, ((y1 + 1) / float(h)) + pad)
            candidates.append((cnt, nx0, ny0, max(0.01, nx1 - nx0), max(0.01, ny1 - ny0)))

    candidates.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, Any]] = []
    for idx, (_cnt, nx, ny, nw, nh) in enumerate(candidates[:3], start=1):
        out.append(
            {
                "x": round(nx, 4),
                "y": round(ny, 4),
                "w": round(nw, 4),
                "h": round(nh, 4),
                "label": f"Pixel diff #{idx}",
                "side": "both",
                "source": "diff",
                "auto_detected": True,
            }
        )
    return out


def _package_defect_media(
    defect: dict[str, Any],
    path_id: str,
    session_dir: str,
    repo_root: str,
    out_dir: str,
    stitch_videos: bool,
) -> dict[str, Any]:
    defect_id = str(defect["defect_id"])
    dst_dir = os.path.join(out_dir, "media", path_id, defect_id)

    before_obj = defect.get("before") or {}
    after_obj = defect.get("after") or {}

    b_frame_src = _resolve_media_path(before_obj.get("frame"), session_dir, repo_root)
    a_frame_src = _resolve_media_path(after_obj.get("frame"), session_dir, repo_root)
    b_frame_dst = _copy_image_asset(b_frame_src, dst_dir, "before")
    a_frame_dst = _copy_image_asset(a_frame_src, dst_dir, "after")

    b_vid_src = _resolve_media_path(before_obj.get("video"), session_dir, repo_root)
    a_vid_src = _resolve_media_path(after_obj.get("video"), session_dir, repo_root)

    b_vid_dst: str | None = None
    a_vid_dst: str | None = None
    cmp_vid_dst: str | None = None
    cmp_vid_layout: dict[str, float] | None = None

    has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    if stitch_videos and has_ffmpeg and defect.get("category") == "motion":
        if b_vid_src:
            b_vid_dst = _trim_or_transcode_clip(
                b_vid_src,
                os.path.join(dst_dir, "before.mp4"),
                start_sec=before_obj.get("clip_start_sec"),
                end_sec=before_obj.get("clip_end_sec"),
            )
        if a_vid_src:
            a_vid_dst = _trim_or_transcode_clip(
                a_vid_src,
                os.path.join(dst_dir, "after.mp4"),
                start_sec=after_obj.get("clip_start_sec"),
                end_sec=after_obj.get("clip_end_sec"),
            )
        if b_vid_dst and a_vid_dst:
            cmp_vid_dst = _stitch_side_by_side(
                b_vid_dst,
                a_vid_dst,
                os.path.join(dst_dir, "compare.mp4"),
            )
            cmp_vid_layout = _compute_stitched_video_layout(b_vid_dst, a_vid_dst)
    else:
        if b_vid_src:
            os.makedirs(dst_dir, exist_ok=True)
            b_vid_dst = os.path.join(dst_dir, "before.mp4")
            shutil.copy2(b_vid_src, b_vid_dst)
        if a_vid_src:
            os.makedirs(dst_dir, exist_ok=True)
            a_vid_dst = os.path.join(dst_dir, "after.mp4")
            shutil.copy2(a_vid_src, a_vid_dst)

    def _rel(p: str | None) -> str | None:
        return os.path.relpath(p, out_dir).replace(os.sep, "/") if p else None

    raw_annotations = defect.get("annotations")
    audit_annotations: list[dict[str, Any]] = []
    if isinstance(raw_annotations, list) and len(raw_annotations) > 0:
        audit_annotations = [
            {**ann, "source": "audit", "auto_detected": False}
            for ann in exploration_map._normalize_annotations(raw_annotations)
        ]
    diff_annotations: list[dict[str, Any]] = []
    if b_frame_dst and a_frame_dst:
        diff_annotations = _detect_diff_annotations(b_frame_dst, a_frame_dst)
    packaged_annotations = audit_annotations + diff_annotations

    b_frame_dim = _probe_image_dimensions(b_frame_dst) if b_frame_dst else None
    a_frame_dim = _probe_image_dimensions(a_frame_dst) if a_frame_dst else None
    return {
        "defect_id": defect_id,
        "path_id": path_id,
        "scene_screen": str(defect.get("scene_screen") or ""),
        "step_index": defect.get("step_index"),
        "title": str(defect.get("title") or defect_id),
        "category": str(defect.get("category") or "static"),
        "severity": str(defect.get("severity") or "medium"),
        "status": str(defect.get("status") or "open"),
        "what_changed": list(defect.get("what_changed") or []),
        "fix_summary": str(defect.get("fix_summary") or ""),
        "changed_files": list(defect.get("changed_files") or []),
        "annotations": packaged_annotations,
        "before": {
            "frame_rel": _rel(b_frame_dst),
            "frame_size": [b_frame_dim[0], b_frame_dim[1]] if b_frame_dim else None,
            "video_rel": _rel(b_vid_dst),
            "video_size": _safe_video_dimensions(b_vid_dst),
            "note": str(before_obj.get("note") or ""),
            "run_dir": str(before_obj.get("run_dir") or ""),
        },
        "after": {
            "frame_rel": _rel(a_frame_dst),
            "frame_size": [a_frame_dim[0], a_frame_dim[1]] if a_frame_dim else None,
            "video_rel": _rel(a_vid_dst),
            "video_size": _safe_video_dimensions(a_vid_dst),
            "note": str(after_obj.get("note") or ""),
            "run_dir": str(after_obj.get("run_dir") or ""),
        },
        "compare_video_rel": _rel(cmp_vid_dst),
        "compare_video_size": _safe_video_dimensions(cmp_vid_dst),
        "compare_video_layout": cmp_vid_layout,
        "round_id": str(defect.get("round_id") or "").strip() or None,
        "wave": defect.get("wave") if isinstance(defect.get("wave"), int) else None,
    }


_RUN_TOKEN_RE = re.compile(r"(?:^|[/\\])(run-[1-9][0-9]*)(?:$|[/\\])", re.IGNORECASE)
_RUN_INLINE_RE = re.compile(r"\b(run-[1-9][0-9]*)\b", re.IGNORECASE)


def _extract_run_tokens(*values: Any) -> list[str]:
    """Extract normalized `run-<N>` tokens from frame/video/run_dir strings."""
    found: list[str] = []
    for raw in values:
        if not raw:
            continue
        text = str(raw).strip()
        if not text:
            continue
        for regex in (_RUN_TOKEN_RE, _RUN_INLINE_RE):
            for match in regex.finditer(text):
                tok = match.group(1).lower()
                if tok not in found:
                    found.append(tok)
    return found


def _run_token_number(tok: str) -> int:
    m = re.match(r"^run-([1-9][0-9]*)$", tok)
    return int(m.group(1)) if m else 0


def _parse_iso_utc(raw: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _normalize_report_round_status(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("pass", "passed"):
        return "passed"
    if s in ("fail", "failed"):
        return "failed"
    if s in ("in_progress", "deferred"):
        return s
    return "passed"


def _reconstruct_session_rounds(
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """
    Reconstruct per-round isolated metadata across `state.json`, `exploration_map.json`,
    explicit `defect.round_id`, `run-<N>` capture paths, and round timestamps.
    """
    state_data: dict[str, Any] = {}
    state_path = os.path.join(session_dir, "state.json")
    if os.path.isfile(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                state_data = loaded
        except (OSError, ValueError):
            state_data = {}

    wave_commits: dict[int, str] = {}
    round_to_wave: dict[str, int] = {}
    for w_entry in state_data.get("waves") or []:
        if not isinstance(w_entry, dict):
            continue
        w_num = w_entry.get("wave")
        if isinstance(w_num, int) and w_num > 0:
            wave_commits[w_num] = str(w_entry.get("commit") or "").strip()
            for rid in w_entry.get("rounds") or []:
                r_clean = str(rid or "").strip()
                if r_clean and r_clean not in round_to_wave:
                    round_to_wave[r_clean] = w_num

    known_pids = {p["path_id"] for p in packaged_paths}
    round_map: dict[str, dict[str, Any]] = {}

    def _ensure_round_rec(rid: str) -> dict[str, Any]:
        if rid not in round_map:
            round_map[rid] = {
                "round_id": rid,
                "round_index": None,
                "wave": round_to_wave.get(rid),
                "status": "passed",
                "duration_sec": None,
                "recorded_at": "",
                "notes": "",
                "path_ids": [],
                "defect_ids": [],
                "run_tokens": [],
            }
        return round_map[rid]

    for sr in state_data.get("rounds") or []:
        if not isinstance(sr, dict):
            continue
        rid = str(sr.get("round_id") or "").strip()
        if not rid:
            continue
        rec = _ensure_round_rec(rid)
        if isinstance(sr.get("wave"), int) and sr["wave"] > 0:
            rec["wave"] = sr["wave"]
        rec["status"] = _normalize_report_round_status(sr.get("status"))
        dur = sr.get("total_duration_sec")
        if dur is None:
            dur = sr.get("duration_sec")
        if dur is not None:
            try:
                rec["duration_sec"] = round(float(dur), 2)
            except (TypeError, ValueError):
                pass
        if sr.get("recorded_at"):
            rec["recorded_at"] = str(sr["recorded_at"]).strip()
        if sr.get("notes"):
            rec["notes"] = str(sr["notes"]).strip()
        spid = str(sr.get("path_id") or "").strip()
        if spid and spid in known_pids and spid not in rec["path_ids"]:
            rec["path_ids"].append(spid)
        for did in sr.get("defect_ids") or []:
            dclean = str(did or "").strip()
            if dclean and dclean not in rec["defect_ids"]:
                rec["defect_ids"].append(dclean)
        for tok in _extract_run_tokens(*(sr.get("audited_frames") or []), sr.get("run_dir")):
            if tok not in rec["run_tokens"]:
                rec["run_tokens"].append(tok)

    for mr in raw_map.get("rounds") or []:
        if not isinstance(mr, dict):
            continue
        rid = str(mr.get("round_id") or "").strip()
        if not rid:
            continue
        rec = _ensure_round_rec(rid)
        if isinstance(mr.get("round_index"), int) and mr["round_index"] > 0:
            rec["round_index"] = mr["round_index"]
        if isinstance(mr.get("wave"), int) and mr["wave"] > 0:
            rec["wave"] = mr["wave"]
        if mr.get("status"):
            rec["status"] = _normalize_report_round_status(mr.get("status"))
        if mr.get("duration_sec") is not None and rec["duration_sec"] is None:
            try:
                rec["duration_sec"] = round(float(mr["duration_sec"]), 2)
            except (TypeError, ValueError):
                pass
        if mr.get("recorded_at") and not rec["recorded_at"]:
            rec["recorded_at"] = str(mr["recorded_at"]).strip()
        if mr.get("notes") and not rec["notes"]:
            rec["notes"] = str(mr["notes"]).strip()
        for cand_pid in [mr.get("path_id"), *(mr.get("path_ids") or [])]:
            cp = str(cand_pid or "").strip()
            if cp and cp in known_pids and cp not in rec["path_ids"]:
                rec["path_ids"].append(cp)
        for did in mr.get("defect_ids") or []:
            dclean = str(did or "").strip()
            if dclean and dclean not in rec["defect_ids"]:
                rec["defect_ids"].append(dclean)
        for tok in _extract_run_tokens(mr.get("run_dir")):
            if tok not in rec["run_tokens"]:
                rec["run_tokens"].append(tok)

    raw_paths = raw_map.get("paths") or []
    for rp in raw_paths:
        if not isinstance(rp, dict):
            continue
        rpid = str(rp.get("path_id") or "").strip()
        for snap_key in ("baseline", "final"):
            snap = rp.get(snap_key)
            if isinstance(snap, dict) and str(snap.get("round_id") or "").strip():
                srid = str(snap["round_id"]).strip()
                rec = _ensure_round_rec(srid)
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)
        for rd in rp.get("defects") or []:
            if not isinstance(rd, dict):
                continue
            drid = str(rd.get("round_id") or "").strip()
            if drid:
                rec = _ensure_round_rec(drid)
                if isinstance(rd.get("wave"), int) and rd["wave"] > 0 and not rec["wave"]:
                    rec["wave"] = rd["wave"]
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)

    raw_path_by_id = {
        str(rp.get("path_id") or ""): rp
        for rp in raw_paths
        if isinstance(rp, dict) and rp.get("path_id")
    }
    pkg_path_by_id = {p["path_id"]: p for p in packaged_paths}

    # Fallback synthesis when neither state.json nor exploration_map.json recorded rounds
    if not round_map:
        defect_run_nums: list[int] = []
        for rp in raw_paths:
            if not isinstance(rp, dict):
                continue
            for rd in rp.get("defects") or []:
                if not isinstance(rd, dict):
                    continue
                a_obj = rd.get("after") or {}
                b_obj = rd.get("before") or {}
                toks = _extract_run_tokens(
                    a_obj.get("frame"), a_obj.get("video"), a_obj.get("run_dir"),
                    b_obj.get("frame"), b_obj.get("video"), b_obj.get("run_dir"),
                )
                if toks:
                    defect_run_nums.append(_run_token_number(toks[0]))

        distinct_runs = sorted({n for n in defect_run_nums if n > 0})
        if len(distinct_runs) >= 2:
            for idx, rnum in enumerate(distinct_runs, start=1):
                rid = f"round_{idx:02d}"
                rec = _ensure_round_rec(rid)
                rec["round_index"] = idx
                rec["run_tokens"].append(f"run-{rnum}")
            rounds_explicit = True
        else:
            out_rounds: list[dict[str, Any]] = []
            for idx, pkg_p in enumerate(packaged_paths, start=1):
                rid = f"round_{idx:02d}"
                label = f"Round {idx}"
                d_keys: list[str] = []
                fixed_cnt = 0
                for pkg_d in pkg_p.get("defects") or []:
                    pkg_d["round_id"] = rid
                    pkg_d["round_index"] = idx
                    pkg_d["round_label"] = label
                    d_keys.append(f"{pkg_p['path_id']}::{pkg_d['defect_id']}")
                    if pkg_d.get("status") == "fixed":
                        fixed_cnt += 1
                out_rounds.append(
                    {
                        "round_id": rid,
                        "round_index": idx,
                        "label": label,
                        "wave": None,
                        "commit": "",
                        "status": pkg_p.get("status") if pkg_p.get("status") in ("passed", "in_progress", "deferred") else "passed",
                        "duration_sec": None,
                        "recorded_at": "",
                        "notes": "",
                        "path_ids": [pkg_p["path_id"]],
                        "primary_path_id": pkg_p["path_id"],
                        "defect_ids": [k.split("::", 1)[1] for k in d_keys if "::" in k],
                        "defect_keys": d_keys,
                        "defects_total": len(d_keys),
                        "defects_fixed": fixed_cnt,
                        "refined": len(d_keys) > 0,
                        "run_dirs": [],
                    }
                )
            return (out_rounds, len(out_rounds) > 1)
    else:
        rounds_explicit = True

    round_list = list(round_map.values())
    for pos, rec in enumerate(round_list, start=1):
        if not rec["round_index"]:
            m_num = re.search(r"0*([1-9][0-9]*)$", rec["round_id"])
            rec["round_index"] = int(m_num.group(1)) if m_num else pos
        rec["_recorded_dt"] = _parse_iso_utc(rec.get("recorded_at"))
        rec["defect_keys"] = []

    dated_rounds = [r for r in round_list if r["_recorded_dt"] is not None]
    dated_rounds.sort(key=lambda r: r["_recorded_dt"])

    # Attribute every packaged defect to its originating round (5-tier precedence)
    for pkg_p in packaged_paths:
        pid = pkg_p["path_id"]
        rp = raw_path_by_id.get(pid) or {}
        raw_defects_by_id = {
            str(rd.get("defect_id") or ""): rd
            for rd in (rp.get("defects") or [])
            if isinstance(rd, dict) and rd.get("defect_id")
        }
        for pkg_d in pkg_p.get("defects") or []:
            did = pkg_d["defect_id"]
            rd = raw_defects_by_id.get(did) or {}
            chosen: dict[str, Any] | None = None

            # Tier 1: Explicit defect.round_id
            explicit_rid = str(rd.get("round_id") or pkg_d.get("round_id") or "").strip()
            if explicit_rid and explicit_rid in round_map:
                chosen = round_map[explicit_rid]

            # Tier 2: Explicit round.defect_ids membership
            if chosen is None:
                for cand in round_list:
                    if did in cand["defect_ids"] and (not cand["path_ids"] or pid in cand["path_ids"]):
                        chosen = cand
                        break
                if chosen is None:
                    for cand in round_list:
                        if did in cand["defect_ids"]:
                            chosen = cand
                            break

            # Tier 3: Capture run-<N> correlation (prefer after, then before)
            if chosen is None:
                a_obj = rd.get("after") or {}
                b_obj = rd.get("before") or {}
                after_toks = set(
                    _extract_run_tokens(a_obj.get("frame"), a_obj.get("video"), a_obj.get("run_dir"))
                )
                before_toks = set(
                    _extract_run_tokens(b_obj.get("frame"), b_obj.get("video"), b_obj.get("run_dir"))
                )
                for tok_set in (after_toks, before_toks):
                    if not tok_set:
                        continue
                    matches = [c for c in round_list if tok_set.intersection(c["run_tokens"])]
                    if matches:
                        pid_matches = [c for c in matches if pid in c["path_ids"]]
                        chosen = pid_matches[0] if pid_matches else matches[0]
                        break

            # Tier 4: Round timestamp window correlation
            if chosen is None and dated_rounds:
                d_dt = _parse_iso_utc(rd.get("updated_at") or rd.get("created_at"))
                if d_dt is not None:
                    tolerance = dt.timedelta(seconds=15)
                    for cand in dated_rounds:
                        if d_dt <= cand["_recorded_dt"] + tolerance:
                            chosen = cand
                            break
                    if chosen is None:
                        chosen = dated_rounds[-1]

            # Tier 5: Path match or final round fallback
            if chosen is None:
                for cand in round_list:
                    if pid in cand["path_ids"]:
                        chosen = cand
                        break
                if chosen is None and round_list:
                    chosen = round_list[-1]

            if chosen is not None:
                d_key = f"{pid}::{did}"
                if d_key not in chosen["defect_keys"]:
                    chosen["defect_keys"].append(d_key)
                if pid not in chosen["path_ids"]:
                    chosen["path_ids"].append(pid)
                pkg_d["round_id"] = chosen["round_id"]

    # Resolve path_ids for clean-pass rounds (0 defects) when not explicitly set
    for idx, rec in enumerate(round_list):
        if rec["path_ids"]:
            continue
        r_toks = set(rec["run_tokens"])
        if r_toks:
            for pid, rp in raw_path_by_id.items():
                b_snap = rp.get("baseline") or {}
                f_snap = rp.get("final") or {}
                p_toks = set(
                    _extract_run_tokens(
                        b_snap.get("run_dir"), b_snap.get("overview_frame"),
                        f_snap.get("run_dir"), f_snap.get("overview_frame"),
                    )
                )
                if r_toks.intersection(p_toks) and pid not in rec["path_ids"]:
                    rec["path_ids"].append(pid)
        if not rec["path_ids"] and rec["notes"]:
            notes_low = rec["notes"].lower()
            for pid in packaged_paths:
                cand_id = pid["path_id"]
                if cand_id.lower() in notes_low and cand_id not in rec["path_ids"]:
                    rec["path_ids"].append(cand_id)
        if not rec["path_ids"] and rec["_recorded_dt"] is not None:
            prev_dt = round_list[idx - 1]["_recorded_dt"] if idx > 0 else None
            upper_dt = rec["_recorded_dt"] + dt.timedelta(seconds=15)
            for pid, rp in raw_path_by_id.items():
                for snap_key in ("baseline", "final"):
                    snap_dt = _parse_iso_utc((rp.get(snap_key) or {}).get("recorded_at"))
                    if snap_dt is not None and snap_dt <= upper_dt and (prev_dt is None or snap_dt > prev_dt):
                        if pid not in rec["path_ids"]:
                            rec["path_ids"].append(pid)
        if not rec["path_ids"] and len(packaged_paths) == 1:
            rec["path_ids"].append(packaged_paths[0]["path_id"])

    # Emit normalized MODEL.rounds and stamp final labels on packaged defects
    defect_lookup: dict[str, dict[str, Any]] = {
        f"{p['path_id']}::{d['defect_id']}": d
        for p in packaged_paths
        for d in (p.get("defects") or [])
    }
    used_indices: set[int] = set()
    packaged_rounds: list[dict[str, Any]] = []
    for seq_num, rec in enumerate(round_list, start=1):
        r_idx = int(rec["round_index"] or seq_num)
        if r_idx in used_indices:
            r_idx = seq_num
        used_indices.add(r_idx)
        label = f"Round {r_idx}"
        w_num = rec["wave"] if isinstance(rec.get("wave"), int) else None
        commit_sha = wave_commits.get(w_num, "") if w_num is not None else ""

        fixed_cnt = 0
        for d_key in rec["defect_keys"]:
            d_obj = defect_lookup.get(d_key)
            if d_obj is not None:
                d_obj["round_id"] = rec["round_id"]
                d_obj["round_index"] = r_idx
                d_obj["round_label"] = label
                if w_num is not None and d_obj.get("wave") is None:
                    d_obj["wave"] = w_num
                if d_obj.get("status") == "fixed":
                    fixed_cnt += 1

        primary_pid = rec["path_ids"][0] if rec["path_ids"] else (
            packaged_paths[0]["path_id"] if packaged_paths else ""
        )
        packaged_rounds.append(
            {
                "round_id": rec["round_id"],
                "round_index": r_idx,
                "label": label,
                "wave": w_num,
                "commit": commit_sha,
                "status": rec["status"],
                "duration_sec": rec["duration_sec"],
                "recorded_at": rec["recorded_at"],
                "notes": rec["notes"],
                "path_ids": list(rec["path_ids"]),
                "primary_path_id": primary_pid if primary_pid in pkg_path_by_id else "",
                "defect_ids": [k.split("::", 1)[1] for k in rec["defect_keys"] if "::" in k],
                "defect_keys": list(rec["defect_keys"]),
                "defects_total": len(rec["defect_keys"]),
                "defects_fixed": fixed_cnt,
                "refined": len(rec["defect_keys"]) > 0,
                "run_dirs": list(rec["run_tokens"]),
            }
        )

    return (packaged_rounds, rounds_explicit)


def _render_summary_markdown(model: dict[str, Any]) -> str:
    lines: list[str] = []
    app_name = model.get("app_name") or "Application"
    platform = model.get("platform") or ""
    session_id = model.get("session_id") or ""
    stats = model["stats"]

    lines.append(f"# {app_name} — Before / After Comparison Summary")
    lines.append("")
    lines.append(f"- **Session:** `{session_id}`")
    if platform:
        lines.append(f"- **Platform:** {platform}")
    if model.get("root_screen"):
        lines.append(f"- **Root Screen:** `{model['root_screen']}`")
    lines.append(f"- **Interactive Offline Report:** [index.html](index.html)")
    lines.append(
        f"- **Exploration Path Coverage:** {stats['paths_passed']} / {stats['paths_total']} passed "
        f"({stats['screens_total']} screens mapped)"
    )
    lines.append(
        f"- **Resolved Issues:** {stats['defects_fixed']} / {stats['defects_total']} fixed "
        f"({stats['defects_static']} static, {stats['defects_motion']} motion)"
    )
    if stats.get("rounds_total", 0) > 0:
        lines.append(
            f"- **Refinement Rounds:** {stats['rounds_total']} total "
            f"({stats.get('rounds_refined', 0)} refined)"
        )
    lines.append("")
    if model.get("rounds"):
        lines.append("## Refinement Rounds")
        lines.append("")
        lines.append("| Round | Wave | Path(s) | Status | Fixed Issues |")
        lines.append("| --- | --- | --- | --- | --- |")
        path_titles = {p["path_id"]: p["title"] for p in model["paths"]}
        for r in model["rounds"]:
            if r.get("wave") and r.get("commit"):
                wave_cell = f"Wave {r['wave']} (`{r['commit']}`)"
            elif r.get("wave"):
                wave_cell = f"Wave {r['wave']}"
            else:
                wave_cell = "—"
            p_labels = [f"{path_titles.get(pid, pid)} (`{pid}`)" for pid in (r.get("path_ids") or [])]
            path_cell = ", ".join(p_labels) if p_labels else "—"
            fix_cell = f"{r['defects_fixed']}/{r['defects_total']}" if r["defects_total"] > 0 else "Clean pass"
            lines.append(f"| {r['label']} (`{r['round_id']}`) | {wave_cell} | {path_cell} | {r['status']} | {fix_cell} |")
        lines.append("")
    src_md = report_product_a.render_markdown_sections(model)
    if src_md:
        lines.append(src_md.strip())
        lines.append("")
    lines.append("## Exploration Path Coverage")
    lines.append("")
    lines.append("| Path | Priority | Status | Fixed Issues | Entrance Overview |")
    lines.append("| --- | --- | --- | --- | --- |")
    for p in model["paths"]:
        fixed_cnt = sum(1 for d in p["defects"] if d["status"] == "fixed")
        total_cnt = len(p["defects"])
        base_rel = p["baseline"].get("frame_rel") if p.get("baseline") else None
        fin_rel = p["final"].get("frame_rel") if p.get("final") else None
        if p.get("entrance_changed") and base_rel and fin_rel:
            entrance_cell = f"[Before]({base_rel}) / [After]({fin_rel})"
        elif fin_rel or base_rel:
            entrance_cell = f"[Scene]({fin_rel or base_rel})"
        else:
            entrance_cell = "—"
        lines.append(f"| {p['title']} (`{p['path_id']}`) | {p['priority']} | {p['status']} | {fixed_cnt}/{total_cnt} | {entrance_cell} |")

    lines.append("")
    lines.append("## All Fixed & Tracked Issues")
    lines.append("")
    all_defects = [{**d, "path_title": p["title"]} for p in model["paths"] for d in p["defects"]]
    if not all_defects:
        lines.append("No visual or motion defects were recorded in this session.")
    else:
        for d in all_defects:
            cat_label = "Motion & Transition" if d["category"] == "motion" else "Static Layout"
            lines.append(f"### [{d['status'].upper()}] {d['title']} (`{d['defect_id']}`)")
            lines.append("")
            lines.append(f"- **Exploration Path:** {d['path_title']} (`{d['path_id']}`)")
            if d["scene_screen"]:
                lines.append(f"- **Scene:** `{d['scene_screen']}`")
            lines.append(f"- **Category / Severity:** {cat_label} / {d['severity']}")
            if d.get("what_changed"):
                lines.append("- **What Changed:**")
                for bullet in d["what_changed"]:
                    lines.append(f"  - {bullet}")
            else:
                if d["before"]["note"]:
                    lines.append(f"- **Before:** {d['before']['note']}")
                if d["after"]["note"]:
                    lines.append(f"- **After:** {d['after']['note']}")
            if d["fix_summary"]:
                lines.append(f"- **Technical Change:** {d['fix_summary']}")
            if d["changed_files"]:
                files_str = ", ".join(f"`{f}`" for f in d["changed_files"])
                lines.append(f"- **Changed Files:** {files_str}")
            lines.append("")
            if d["compare_video_rel"]:
                lines.append(f"- **Side-by-Side Motion Clip:** [compare.mp4]({d['compare_video_rel']})")
            elif d["before"]["video_rel"] or d["after"]["video_rel"]:
                vparts = []
                if d["before"]["video_rel"]:
                    vparts.append(f"[Before Clip]({d['before']['video_rel']})")
                if d["after"]["video_rel"]:
                    vparts.append(f"[After Clip]({d['after']['video_rel']})")
                lines.append(f"- **Motion Clips:** {' | '.join(vparts)}")

            if d["before"]["frame_rel"] or d["after"]["frame_rel"]:
                src_ctx = model.get("source_context")
                three_way = (
                    report_product_a.render_defect_three_way_table(d, src_ctx["source_label"])
                    if isinstance(src_ctx, dict)
                    else None
                )
                if three_way:
                    lines.extend(three_way)
                else:
                    lines.append("")
                    lines.append("| Before | After |")
                    lines.append("| --- | --- |")
                    b_cell = f"![Before]({d['before']['frame_rel']})" if d["before"]["frame_rel"] else "_No frame_"
                    a_cell = f"![After]({d['after']['frame_rel']})" if d["after"]["frame_rel"] else "_No frame_"
                    lines.append(f"| {b_cell} | {a_cell} |")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _tarjan_sccs(nodes: list[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """Compute strongly connected components deterministically in Tarjan order."""
    node_set = set(nodes)
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index_counter
        indices[v] = index_counter
        lowlink[v] = index_counter
        index_counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in node_set:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for sid in nodes:
        if sid not in indices:
            strongconnect(sid)
    return sccs


def _compute_layered_graph_layout(
    screens: list[dict[str, Any]],
    paths: list[dict[str, Any]],
    root_screen: str | None = None,
) -> dict[str, Any]:
    """Compute a 4-stage Sugiyama layered directed graph layout anchored at `root_screen`.

    Stages:
      0. Inject minimal `direct_entry` dashed bridges only for non-solid source SCCs.
      1. Solid-first DFS cycle breaking seeded from `root_screen`.
      2. Longest-path topological layering with `root_screen` pinned at Layer 0.
      3. Virtual routing nodes for multi-layer edges + multi-pass barycenter ordering.
      4. Straight-chain alignment, deduplicated self-loops, and ranked node path lists.
    """
    node_w = 196
    node_h = 58
    col_gap = 84
    row_gap = 26
    col_step = node_w + col_gap
    row_step = node_h + row_gap
    pad_x = 48
    pad_y = 48

    screen_meta: dict[str, dict[str, Any]] = {}
    appearance_order: list[str] = []

    def ensure_screen(sid: str, title: str | None = None) -> None:
        if not sid:
            return
        if sid not in screen_meta:
            screen_meta[sid] = {"screen_id": sid, "title": title or sid}
            appearance_order.append(sid)
        elif title and screen_meta[sid].get("title") == sid:
            screen_meta[sid]["title"] = title

    for s in screens:
        sid = str(s.get("screen_id") or "")
        if sid:
            ensure_screen(sid, str(s.get("title") or sid))

    defect_counts: dict[str, int] = {}
    topo_map: dict[tuple[str, str], dict[str, Any]] = {}
    topo_order: list[tuple[str, str]] = []
    self_loop_map: dict[str, dict[str, Any]] = {}
    direct_entry_paths_by_entry: dict[str, list[str]] = {}
    direct_entry_order: list[str] = []

    for p in paths:
        pid = str(p.get("path_id") or "")
        entry = str(p.get("entry_screen") or "")
        focus = str(p.get("focus_screen") or "")
        if entry:
            ensure_screen(entry)
        if p.get("direct_entry") and entry:
            if entry not in direct_entry_paths_by_entry:
                direct_entry_paths_by_entry[entry] = []
                direct_entry_order.append(entry)
            if pid and pid not in direct_entry_paths_by_entry[entry]:
                direct_entry_paths_by_entry[entry].append(pid)

        for st in p.get("steps") or []:
            u = str(st.get("from_screen") or "")
            v = str(st.get("to_screen") or "")
            act = str(st.get("action") or st.get("accessibility_target") or "navigate")
            if u:
                ensure_screen(u)
            if v:
                ensure_screen(v)
            if u and v:
                if u == v:
                    if u not in self_loop_map:
                        self_loop_map[u] = {"from": u, "to": u, "path_ids": [], "actions": []}
                    if pid and pid not in self_loop_map[u]["path_ids"]:
                        self_loop_map[u]["path_ids"].append(pid)
                    if act and act not in self_loop_map[u]["actions"]:
                        self_loop_map[u]["actions"].append(act)
                else:
                    pair = (u, v)
                    if pair not in topo_map:
                        topo_map[pair] = {
                            "from": u,
                            "to": v,
                            "edge_kind": "transition",
                            "path_ids": [],
                            "actions": [],
                        }
                        topo_order.append(pair)
                    if pid and pid not in topo_map[pair]["path_ids"]:
                        topo_map[pair]["path_ids"].append(pid)
                    if act and act not in topo_map[pair]["actions"]:
                        topo_map[pair]["actions"].append(act)

        for d in p.get("defects") or []:
            sc = str(d.get("scene_screen") or "").strip()
            target_sc = sc if sc in screen_meta else (focus if focus in screen_meta else entry)
            if target_sc in screen_meta:
                defect_counts[target_sc] = defect_counts.get(target_sc, 0) + 1

    if not appearance_order:
        return {"nodes": [], "edges": [], "width": 560, "height": 240}

    resolved_root = str(root_screen or "").strip()
    if resolved_root and resolved_root in screen_meta:
        effective_root = resolved_root
    elif paths and str(paths[0].get("entry_screen") or "") in screen_meta:
        effective_root = str(paths[0]["entry_screen"])
    else:
        effective_root = appearance_order[0]

    # Stage 0: Compute solid-only reachability from `effective_root` and inject minimal dashed bridges
    solid_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for u, v in topo_order:
        solid_adj[u].append(v)

    solid_reachable: set[str] = {effective_root}
    rq: list[str] = [effective_root]
    while rq:
        cur = rq.pop(0)
        for nxt in solid_adj[cur]:
            if nxt not in solid_reachable:
                solid_reachable.add(nxt)
                rq.append(nxt)

    non_solid = [sid for sid in appearance_order if sid not in solid_reachable]
    direct_order: list[tuple[str, str]] = []
    if non_solid:
        sccs = _tarjan_sccs(non_solid, solid_adj)
        comp_of: dict[str, int] = {}
        for cid, comp in enumerate(sccs):
            for sid in comp:
                comp_of[sid] = cid
        comp_indeg = {cid: 0 for cid in range(len(sccs))}
        non_solid_set = set(non_solid)
        for u, v in topo_order:
            if u in non_solid_set and v in non_solid_set:
                cu, cv = comp_of[u], comp_of[v]
                if cu != cv:
                    comp_indeg[cv] += 1

        app_rank_map = {sid: idx for idx, sid in enumerate(appearance_order)}
        direct_rank_map = {sid: idx for idx, sid in enumerate(direct_entry_order)}
        for cid, comp in enumerate(sccs):
            if comp_indeg[cid] != 0:
                continue
            direct_candidates = [sid for sid in comp if sid in direct_entry_paths_by_entry]
            if direct_candidates:
                target_sid = min(direct_candidates, key=lambda s: direct_rank_map[s])
            else:
                target_sid = min(comp, key=lambda s: app_rank_map[s])
            pair = (effective_root, target_sid)
            if pair not in topo_map:
                topo_map[pair] = {
                    "from": effective_root,
                    "to": target_sid,
                    "edge_kind": "direct_entry",
                    "path_ids": list(direct_entry_paths_by_entry.get(target_sid) or []),
                    "actions": ["Direct entry (skipped launch flow)"],
                }
                direct_order.append(pair)

    all_edge_pairs = topo_order + direct_order

    # Stage 1: Solid-first cycle breaking via DFS seeded at `effective_root`
    raw_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    raw_indeg: dict[str, int] = {sid: 0 for sid in appearance_order}
    for u, v in topo_order:
        raw_adj[u].append(v)
        raw_indeg[v] += 1
    for u, v in direct_order:
        raw_adj[u].append(v)
        raw_indeg[v] += 1

    dfs_seeds: list[str] = [effective_root]
    for sid in appearance_order:
        if raw_indeg[sid] == 0 and sid not in dfs_seeds:
            dfs_seeds.append(sid)
    for p in paths:
        e = str(p.get("entry_screen") or "")
        if e and e in screen_meta and e not in dfs_seeds:
            dfs_seeds.append(e)
    for sid in appearance_order:
        if sid not in dfs_seeds:
            dfs_seeds.append(sid)

    color: dict[str, int] = {sid: 0 for sid in appearance_order}  # 0=unvisited, 1=active, 2=done
    reversed_pairs: set[tuple[str, str]] = set()

    def dfs(u: str) -> None:
        color[u] = 1
        for v in raw_adj[u]:
            if color[v] == 1:
                reversed_pairs.add((u, v))
            elif color[v] == 0:
                dfs(v)
        color[u] = 2

    for seed in dfs_seeds:
        if color[seed] == 0:
            dfs(seed)

    dag_edges: list[tuple[str, str, tuple[str, str], bool]] = []
    dag_succs: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    dag_preds: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for pair in all_edge_pairs:
        u, v = pair
        is_rev = pair in reversed_pairs
        du, dv = (v, u) if is_rev else (u, v)
        if du == dv:
            continue
        dag_edges.append((du, dv, pair, is_rev))
        if dv not in dag_succs[du]:
            dag_succs[du].append(dv)
            dag_preds[dv].append(du)

    # Stage 2: Longest-path topological layering anchored at `effective_root`
    indeg: dict[str, int] = {sid: len(dag_preds[sid]) for sid in appearance_order}
    topo_seq: list[str] = []
    zero_q: list[str] = [sid for sid in dfs_seeds if indeg[sid] == 0]
    while zero_q:
        u = zero_q.pop(0)
        topo_seq.append(u)
        for v in dag_succs[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                zero_q.append(v)

    layer_of: dict[str, int] = {sid: 0 for sid in appearance_order}
    for u in topo_seq:
        for v in dag_succs[u]:
            if layer_of[v] < layer_of[u] + 1:
                layer_of[v] = layer_of[u] + 1

    # Compact non-root source nodes toward their earliest child while keeping `effective_root` pinned at Layer 0
    for u in reversed(topo_seq):
        if u != effective_root and not dag_preds[u] and dag_succs[u]:
            target_l = min(layer_of[c] for c in dag_succs[u]) - 1
            if target_l > layer_of[u]:
                layer_of[u] = target_l

    min_layer = min(layer_of.values())
    if min_layer != 0:
        for sid in layer_of:
            layer_of[sid] -= min_layer
    max_layer = max(layer_of.values())

    # Stage 3: Virtual routing nodes + multi-pass barycenter crossing minimization
    app_rank = {sid: idx for idx, sid in enumerate(appearance_order)}
    layer_items: dict[int, list[str]] = {l: [] for l in range(max_layer + 1)}
    for sid in sorted(appearance_order, key=lambda s: app_rank[s]):
        layer_items[layer_of[sid]].append(sid)

    is_virtual: set[str] = set()
    edge_chains: list[dict[str, Any]] = []
    seg_next: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    seg_prev: dict[str, list[str]] = {sid: [] for sid in appearance_order}

    for e_idx, (du, dv, orig_pair, is_rev) in enumerate(dag_edges):
        lu = layer_of[du]
        lv = layer_of[dv]
        if lv <= lu:
            raise AssertionError(f"DAG edge {du} -> {dv} violated topological layer order ({lu} -> {lv})")
        chain: list[str] = [du]
        for l in range(lu + 1, lv):
            vid = f"__v_{e_idx}_{l}"
            is_virtual.add(vid)
            layer_of[vid] = l
            layer_items[l].append(vid)
            seg_next[vid] = []
            seg_prev[vid] = []
            chain.append(vid)
        chain.append(dv)
        for a, b in zip(chain, chain[1:]):
            seg_next[a].append(b)
            seg_prev[b].append(a)
        edge_chains.append({"orig": orig_pair, "reversed": is_rev, "chain": chain})

    assert len(edge_chains) == len(dag_edges), "No DAG edges may be dropped during layout."

    for _ in range(6):
        # Forward sweep (left -> right)
        for l in range(1, max_layer + 1):
            prev_pos = {nid: idx for idx, nid in enumerate(layer_items[l - 1])}
            cur_pos = {nid: idx for idx, nid in enumerate(layer_items[l])}

            def bary_left(nid: str) -> tuple[float, int, int]:
                preds = [prev_pos[p] for p in seg_prev.get(nid, []) if p in prev_pos]
                score = (sum(preds) / len(preds)) if preds else float(cur_pos[nid])
                return (score, 1 if nid in is_virtual else 0, cur_pos[nid])

            layer_items[l].sort(key=bary_left)

        # Backward sweep (right -> left)
        for l in range(max_layer - 1, -1, -1):
            next_pos = {nid: idx for idx, nid in enumerate(layer_items[l + 1])}
            cur_pos = {nid: idx for idx, nid in enumerate(layer_items[l])}

            def bary_right(nid: str) -> tuple[float, int, int]:
                succs = [next_pos[s] for s in seg_next.get(nid, []) if s in next_pos]
                score = (sum(succs) / len(succs)) if succs else float(cur_pos[nid])
                return (score, 1 if nid in is_virtual else 0, cur_pos[nid])

            layer_items[l].sort(key=bary_right)

    # Stage 4: Coordinate assignment, straight-chain alignment & non-overlap guarantee
    max_slots = max(len(items) for items in layer_items.values())
    canvas_w = max(560, (max_layer + 1) * node_w + max(0, max_layer) * col_gap + 2 * pad_x)
    canvas_h = max(240, max_slots * row_step - row_gap + 2 * pad_y)

    coords: dict[str, tuple[float, float]] = {}  # top-left for real, or bounding slot for virtual
    for l in range(max_layer + 1):
        items = layer_items[l]
        total_h = len(items) * row_step - (row_gap if items else 0)
        start_y = max(float(pad_y), (canvas_h - total_h) / 2.0)
        x = float(pad_x + l * col_step)
        for idx, nid in enumerate(items):
            y = start_y + idx * row_step
            coords[nid] = (x, y)

    # Gently pull 1-to-1 successors into horizontal alignment when space allows
    for l in range(1, max_layer + 1):
        items = layer_items[l]
        if not items:
            continue
        x = coords[items[0]][0]
        desired: list[float] = []
        for idx, nid in enumerate(items):
            cur_y = coords[nid][1]
            preds = seg_prev.get(nid, [])
            if len(preds) == 1 and len(seg_next.get(preds[0], [])) == 1:
                desired.append(coords[preds[0]][1])
            else:
                desired.append(cur_y)
        # Resolve top-down minimum vertical spacing
        for i in range(1, len(desired)):
            if desired[i] < desired[i - 1] + row_step:
                desired[i] = desired[i - 1] + row_step
        max_allowed = canvas_h - pad_y - node_h
        if desired[-1] > max_allowed:
            shift = desired[-1] - max_allowed
            desired = [y - shift for y in desired]
            for i in range(len(desired) - 2, -1, -1):
                if desired[i] > desired[i + 1] - row_step:
                    desired[i] = desired[i + 1] - row_step
        for idx, nid in enumerate(items):
            y_val = max(float(pad_y), desired[idx])
            if idx > 0 and y_val < coords[items[idx - 1]][1] + row_step:
                y_val = coords[items[idx - 1]][1] + row_step
            coords[nid] = (x, y_val)

    # Expand canvas height cleanly if alignment shifted any item past bottom margin
    max_y_bottom = max(coords[nid][1] + node_h for nid in coords) + pad_y
    if max_y_bottom > canvas_h:
        canvas_h = int(round(max_y_bottom))

    def _ranked_path_ids_for_screen(sid: str) -> list[str]:
        candidates: list[tuple[tuple[int, int, int, int, int], str]] = []
        for p_idx, p in enumerate(paths):
            pid = str(p.get("path_id") or "")
            if not pid:
                continue
            p_entry = str(p.get("entry_screen") or "")
            p_focus = str(p.get("focus_screen") or "")
            p_steps = list(p.get("steps") or [])
            touches_step = any(
                str(st.get("from_screen") or "") == sid or str(st.get("to_screen") or "") == sid
                for st in p_steps
            )
            defect_on_sid = any(
                (str(d.get("scene_screen") or "").strip() or (p_focus if p_focus else p_entry)) == sid
                for d in (p.get("defects") or [])
            )
            if not (p_entry == sid or p_focus == sid or touches_step or defect_on_sid):
                continue
            last_to = str(p_steps[-1].get("to_screen") or "") if p_steps else ""
            rank = (
                0 if defect_on_sid else 1,
                0 if p_focus == sid else 1,
                0 if last_to == sid else 1,
                0 if p_entry == sid else 1,
                p_idx,
            )
            candidates.append((rank, pid))
        candidates.sort(key=lambda item: item[0])
        return [pid for _, pid in candidates]

    nodes_out: list[dict[str, Any]] = []
    for l in range(max_layer + 1):
        for nid in layer_items[l]:
            if nid in is_virtual:
                continue
            x, y = coords[nid]
            meta = screen_meta[nid]
            nodes_out.append(
                {
                    "screen_id": nid,
                    "title": str(meta.get("title") or nid),
                    "layer": l,
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "w": node_w,
                    "h": node_h,
                    "is_root": nid == effective_root,
                    "defect_count": defect_counts.get(nid, 0),
                    "path_ids": _ranked_path_ids_for_screen(nid),
                }
            )

    edges_out: list[dict[str, Any]] = []
    for item in edge_chains:
        orig_u, orig_v = item["orig"]
        info = topo_map[(orig_u, orig_v)]
        action = info["actions"][0] if info["actions"] else "navigate"
        is_rev = bool(item["reversed"])
        chain = list(reversed(item["chain"])) if is_rev else item["chain"]
        pts: list[list[float]] = []
        if is_rev:
            ux, uy = coords[orig_u]
            vx, vy = coords[orig_v]
            y_arch = max(18.0, min(uy, vy) - 34.0)
            pts = [
                [round(ux + node_w * 0.5, 1), round(uy, 1)],
                [round(ux + node_w * 0.5, 1), round(y_arch, 1)],
                [round(vx + node_w * 0.5, 1), round(y_arch, 1)],
                [round(vx + node_w * 0.5, 1), round(vy, 1)],
            ]
        else:
            for idx, nid in enumerate(chain):
                nx, ny = coords[nid]
                cy = ny + node_h * 0.5
                if idx == 0:
                    pts.append([round(nx + node_w, 1), round(cy, 1)])
                elif idx == len(chain) - 1:
                    pts.append([round(nx, 1), round(cy, 1)])
                else:
                    pts.append([round(nx + node_w * 0.5, 1), round(cy, 1)])
        edges_out.append(
            {
                "from": orig_u,
                "to": orig_v,
                "edge_kind": str(info.get("edge_kind") or "transition"),
                "path_ids": list(info["path_ids"]),
                "action": action,
                "reversed": is_rev,
                "points": pts,
            }
        )

    for u in appearance_order:
        if u not in self_loop_map:
            continue
        loop = self_loop_map[u]
        ux, uy = coords[u]
        edges_out.append(
            {
                "from": u,
                "to": u,
                "edge_kind": "self_loop",
                "path_ids": list(loop["path_ids"]),
                "action": loop["actions"][0] if loop["actions"] else "inspect",
                "reversed": True,
                "points": [
                    [round(ux + node_w * 0.72, 1), round(uy, 1)],
                    [round(ux + node_w * 0.85, 1), round(max(12.0, uy - 26.0), 1)],
                    [round(ux + node_w * 0.28, 1), round(max(12.0, uy - 26.0), 1)],
                    [round(ux + node_w * 0.28, 1), round(uy, 1)],
                ],
            }
        )

    return {
        "nodes": nodes_out,
        "edges": edges_out,
        "width": int(round(canvas_w)),
        "height": int(round(canvas_h)),
    }


def _render_offline_html(model: dict[str, Any]) -> str:
    """Render 100% offline self-contained interactive HTML comparison report."""
    if "graph_layout" not in model:
        model = {
            **model,
            "graph_layout": _compute_layered_graph_layout(
                list(model.get("screens") or []),
                list(model.get("paths") or []),
                root_screen=str(model.get("root_screen") or "") or None,
            ),
        }
    title_escaped = html.escape(f"{model.get('app_name') or 'Auto Refine'} — Before / After Comparison Report")
    payload_json = json.dumps(model, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{title_escaped}</title>
<style>
  :root {{
    color-scheme: light dark;
    --sidebar-w: 300px;
    --steps-w: 310px;
    --content-max: 1080px;
    --bg: #fafaf9;
    --surface: #ffffff;
    --surface-subtle: #f2f2ef;
    --ink: #18181b;
    --ink-secondary: #52525b;
    --ink-tertiary: #71717a;
    --hairline: rgba(24, 24, 27, 0.10);
    --hairline-strong: rgba(24, 24, 27, 0.18);
    --btn-bg: linear-gradient(180deg, #ffffff 0%, #f7f7f5 100%);
    --btn-bg-hover: linear-gradient(180deg, #ffffff 0%, #f0f0ec 100%);
    --btn-shadow: 0 1px 2px rgba(24, 24, 27, 0.06), inset 0 1px 0 rgba(255, 255, 255, 0.9);
    --thumb-bg: #ffffff;
    --thumb-shadow: 0 1px 3px rgba(24, 24, 27, 0.12), 0 0 0 0.5px rgba(24, 24, 27, 0.08);
    --track-shadow: inset 0 1px 2px rgba(24, 24, 27, 0.06);
    --route: #2563eb;
    --return-edge: #d97706;
    --dot-pass: #16a34a;
    --dot-warn: #d97706;
    --dot-open: #dc2626;
  }}
  @media (prefers-color-scheme: dark) {{
    :root:not([data-theme="light"]) {{
      --bg: #0c0c0e;
      --surface: #18181b;
      --surface-subtle: #141417;
      --ink: #f4f4f5;
      --ink-secondary: #a1a1aa;
      --ink-tertiary: #71717a;
      --hairline: rgba(255, 255, 255, 0.09);
      --hairline-strong: rgba(255, 255, 255, 0.16);
      --btn-bg: linear-gradient(180deg, #222226 0%, #1a1a1e 100%);
      --btn-bg-hover: linear-gradient(180deg, #2a2a30 0%, #202025 100%);
      --btn-shadow: 0 1px 2px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.07);
      --thumb-bg: #27272b;
      --thumb-shadow: 0 1px 3px rgba(0, 0, 0, 0.5), inset 0 1px 0 rgba(255, 255, 255, 0.10);
      --track-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.45);
      --route: #93c5fd;
      --return-edge: #fbbf24;
      --dot-pass: #4ade80;
      --dot-warn: #fbbf24;
      --dot-open: #f87171;
    }}
  }}
  :root[data-theme="light"] {{
    color-scheme: light;
  }}
  :root[data-theme="dark"] {{
    color-scheme: dark;
    --bg: #0c0c0e;
    --surface: #18181b;
    --surface-subtle: #141417;
    --ink: #f4f4f5;
    --ink-secondary: #a1a1aa;
    --ink-tertiary: #71717a;
    --hairline: rgba(255, 255, 255, 0.09);
    --hairline-strong: rgba(255, 255, 255, 0.16);
    --btn-bg: linear-gradient(180deg, #222226 0%, #1a1a1e 100%);
    --btn-bg-hover: linear-gradient(180deg, #2a2a30 0%, #202025 100%);
    --btn-shadow: 0 1px 2px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.07);
    --thumb-bg: #27272b;
    --thumb-shadow: 0 1px 3px rgba(0, 0, 0, 0.5), inset 0 1px 0 rgba(255, 255, 255, 0.10);
    --track-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.45);
    --route: #93c5fd;
    --return-edge: #fbbf24;
    --dot-pass: #4ade80;
    --dot-warn: #fbbf24;
    --dot-open: #f87171;
  }}
  * {{ box-sizing: border-box; }}
  html {{
    -webkit-text-size-adjust: 100%;
    overflow-x: clip;
  }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 14px;
    line-height: 1.55;
    -webkit-font-smoothing: antialiased;
    overflow-x: clip;
  }}
  .mono {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  h1 {{
    margin: 0;
    font-size: 17px;
    font-weight: 650;
    letter-spacing: -0.02em;
    line-height: 1.25;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  h2 {{
    margin: 0;
    font-size: 22px;
    font-weight: 650;
    letter-spacing: -0.025em;
    line-height: 1.26;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  h3 {{
    margin: 0;
    font-size: 16px;
    font-weight: 600;
    letter-spacing: -0.01em;
    line-height: 1.35;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  .muted {{ color: var(--ink-secondary); font-size: 13px; }}
  .micro-label {{
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    color: var(--ink-tertiary);
  }}
  .section-heading {{
    font-size: 13px;
    font-weight: 600;
    color: var(--ink);
    margin: 0 0 10px 0;
  }}
  .hidden {{ display: none !important; }}

  /* Tactile Controls */
  .segmented {{
    display: inline-flex;
    background: var(--surface-subtle);
    border: 1px solid var(--hairline);
    border-radius: 10px;
    padding: 3px;
    gap: 2px;
    box-shadow: var(--track-shadow);
    max-width: 100%;
  }}
  .seg-btn {{
    appearance: none;
    -webkit-appearance: none;
    border: 0;
    background: transparent;
    color: var(--ink-secondary);
    padding: 6px 12px;
    border-radius: 7px;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    touch-action: manipulation;
    white-space: nowrap;
  }}
  .seg-btn:hover {{ color: var(--ink); }}
  .seg-btn.active {{
    background: var(--thumb-bg);
    color: var(--ink);
    font-weight: 600;
    box-shadow: var(--thumb-shadow);
  }}
  .segmented-sm {{
    border-radius: 8px;
    padding: 2px;
  }}
  .segmented-sm .seg-btn {{
    padding: 5px 10px;
    font-size: 12px;
    border-radius: 6px;
  }}
  .btn {{
    appearance: none;
    -webkit-appearance: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    border: 1px solid var(--hairline-strong);
    background: var(--btn-bg);
    color: var(--ink);
    padding: 6px 11px;
    border-radius: 8px;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    touch-action: manipulation;
    box-shadow: var(--btn-shadow);
    transition: border-color 140ms ease, transform 80ms ease;
    white-space: nowrap;
  }}
  .btn:hover {{
    background: var(--btn-bg-hover);
    border-color: var(--ink-tertiary);
  }}
  .btn:active {{ transform: translateY(0.5px); }}
  .btn:disabled {{
    opacity: 0.38;
    cursor: default;
    transform: none;
  }}
  .btn-ink {{
    background: var(--ink);
    color: var(--bg);
    border-color: var(--ink);
    box-shadow: none;
    font-weight: 600;
  }}
  .btn-ink:hover {{
    background: var(--ink);
    border-color: var(--ink);
    opacity: 0.9;
  }}
  .icon-btn {{
    width: 34px;
    height: 34px;
    padding: 0;
    border-radius: 8px;
    flex: 0 0 auto;
  }}
  .ghost-link {{
    appearance: none;
    -webkit-appearance: none;
    border: 0;
    background: transparent;
    color: var(--ink-secondary);
    padding: 4px 0;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    touch-action: manipulation;
  }}
  .ghost-link:hover {{ color: var(--ink); }}

  /* Quiet Metadata & Status Dots */
  .meta-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px 10px;
    font-size: 12.5px;
    color: var(--ink-secondary);
  }}
  .meta-sep {{ color: var(--ink-tertiary); }}
  .status-pill {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    color: var(--ink);
    font-weight: 500;
  }}
  .status-dot {{
    width: 6px;
    height: 6px;
    border-radius: 999px;
    background: var(--ink-tertiary);
    flex: 0 0 auto;
  }}
  .status-dot.passed, .status-dot.fixed {{ background: var(--dot-pass); }}
  .status-dot.in_progress, .status-dot.motion {{ background: var(--dot-warn); }}
  .status-dot.open, .status-dot.high {{ background: var(--dot-open); }}

  /* Full-Viewport Desktop Workbench */
  .app-shell {{
    display: grid;
    grid-template-columns: var(--sidebar-w) minmax(0, 1fr) var(--steps-w);
    height: 100vh;
    width: 100vw;
    overflow: hidden;
  }}
  .app-shell.steps-overlay-mode {{
    grid-template-columns: var(--sidebar-w) minmax(0, 1fr);
  }}
  .nav-drawer {{
    height: 100vh;
    display: flex;
    flex-direction: column;
    border-right: 1px solid var(--hairline);
    background: var(--surface-subtle);
    min-width: 0;
    overflow: hidden;
  }}
  .steps-drawer {{
    height: 100vh;
    display: flex;
    flex-direction: column;
    border-left: 1px solid var(--hairline);
    background: var(--surface-subtle);
    min-width: 0;
    overflow: hidden;
  }}
  .app-shell.steps-overlay-mode .steps-drawer {{
    display: none;
    position: fixed;
    top: 0;
    right: 0;
    bottom: 0;
    width: min(360px, 92vw);
    height: 100vh;
    z-index: 520;
    background: var(--bg);
    box-shadow: -12px 0 32px rgba(0, 0, 0, 0.28);
  }}
  .app-shell.steps-overlay-mode .steps-drawer.open {{
    display: flex;
  }}
  .steps-head {{
    padding: 16px 14px 12px;
    border-bottom: 1px solid var(--hairline);
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 10px;
  }}
  .steps-head-meta {{
    font-size: 12px;
    color: var(--ink-secondary);
    margin-top: 2px;
    overflow-wrap: anywhere;
  }}
  .steps-scroll {{
    flex: 1;
    overflow-y: auto;
    padding: 12px 14px 20px;
  }}
  .steps-panel-list {{
    display: flex;
    flex-direction: column;
    gap: 10px;
    margin: 0;
    padding: 0;
    list-style: none;
  }}
  .step-card {{
    border: 1px solid var(--hairline);
    background: var(--surface);
    border-radius: 10px;
    padding: 10px 11px;
    display: flex;
    flex-direction: column;
    gap: 5px;
    min-width: 0;
  }}
  .step-card.active {{
    border-color: var(--route);
    box-shadow: 0 0 0 1px var(--route);
  }}
  .step-card-top {{
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 8px;
  }}
  .step-card-title {{
    display: flex;
    align-items: baseline;
    gap: 7px;
    font-size: 13px;
    font-weight: 500;
    min-width: 0;
    overflow-wrap: anywhere;
  }}
  .step-issue-tag {{
    font-size: 10.5px;
    font-weight: 600;
    padding: 1px 6px;
    border-radius: 999px;
    background: color-mix(in srgb, var(--route) 16%, transparent);
    color: var(--route);
    white-space: nowrap;
    flex: 0 0 auto;
  }}
  .step-card-sub {{
    font-size: 11.5px;
    color: var(--ink-secondary);
    padding-left: 25px;
    overflow-wrap: anywhere;
  }}
  .sheet-grab {{ display: none; }}
  .sidebar-head {{
    padding: 16px 14px 12px;
    border-bottom: 1px solid var(--hairline);
    display: flex;
    flex-direction: column;
    gap: 10px;
  }}
  .sidebar-title-row {{
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    gap: 8px;
  }}
  .sidebar-title-row > * {{ min-width: 0; }}
  .hub-back-link {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    margin-bottom: 6px;
    font-size: 11px;
    font-weight: 600;
    color: var(--ink-secondary);
    text-decoration: none;
    transition: color 0.14s ease;
  }}
  .hub-back-link:hover {{ color: var(--ink); }}
  .sidebar-kicker {{
    font-size: 11px;
    font-weight: 600;
    color: var(--ink-tertiary);
    text-transform: uppercase;
    letter-spacing: 0.04em;
    margin-bottom: 2px;
  }}
  .sidebar-summary {{
    font-size: 12px;
    color: var(--ink-secondary);
    font-variant-numeric: tabular-nums;
  }}
  .progress-bar {{
    height: 2px;
    border-radius: 999px;
    background: var(--hairline);
    overflow: hidden;
  }}
  .progress-fill {{
    height: 100%;
    background: var(--dot-pass);
    border-radius: 999px;
  }}
  .sidebar-controls {{
    padding: 10px 12px 8px;
    display: flex;
    flex-direction: column;
    gap: 8px;
    border-bottom: 1px solid var(--hairline);
  }}
  .sidebar-controls .segmented {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    width: 100%;
  }}
  .sidebar-controls .seg-btn {{
    padding: 6px 6px;
    font-size: 12px;
    text-align: center;
  }}
  .round-filter-bar {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 10px;
    padding-bottom: 10px;
    border-bottom: 1px solid var(--hairline);
  }}
  .round-filter-chips {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    flex-wrap: wrap;
  }}
  .round-chip {{
    appearance: none;
    -webkit-appearance: none;
    border: 1px solid var(--hairline-strong);
    background: var(--bg);
    color: var(--ink-secondary);
    border-radius: 999px;
    padding: 3px 9px;
    font: inherit;
    font-size: 11px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    cursor: pointer;
    touch-action: manipulation;
    transition: background 120ms ease, color 120ms ease, border-color 120ms ease;
  }}
  .round-chip:hover {{ color: var(--ink); border-color: var(--ink-tertiary); }}
  .round-chip.active {{
    background: var(--ink);
    color: var(--bg);
    border-color: var(--ink);
  }}
  .round-kbd-hint {{
    font-size: 11px;
    color: var(--ink-tertiary);
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    white-space: nowrap;
  }}
  .round-clean-pass {{
    border: 1px dashed var(--hairline-strong);
    border-radius: 10px;
    background: var(--surface);
    padding: 16px 18px;
    font-size: 13px;
    color: var(--ink-secondary);
  }}
  .round-clean-pass strong {{ color: var(--ink); }}
  .round-badge-btn {{
    appearance: none;
    -webkit-appearance: none;
    border: 1px solid var(--hairline-strong);
    background: var(--surface-subtle);
    color: var(--ink-secondary);
    border-radius: 5px;
    padding: 1px 6px;
    font: inherit;
    font-size: 11px;
    font-weight: 600;
    cursor: pointer;
    touch-action: manipulation;
  }}
  .round-badge-btn:hover {{
    color: var(--ink);
    border-color: var(--ink-tertiary);
  }}
  .map-trigger-btn {{
    appearance: none;
    -webkit-appearance: none;
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid var(--hairline);
    background: var(--bg);
    color: var(--ink);
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    touch-action: manipulation;
  }}
  .map-trigger-btn:hover {{ border-color: var(--hairline-strong); }}
  .map-trigger-btn.active {{
    background: var(--thumb-bg);
    border-color: var(--hairline-strong);
    box-shadow: var(--thumb-shadow);
    font-weight: 600;
  }}
  .map-trigger-left {{
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }}
  .map-trigger-count {{
    font-size: 11.5px;
    color: var(--ink-tertiary);
    font-variant-numeric: tabular-nums;
  }}
  .sidebar-scroll {{
    flex: 1;
    overflow-y: auto;
    padding: 10px 10px 24px;
    min-height: 0;
  }}
  .path-list {{
    display: flex;
    flex-direction: column;
    gap: 2px;
    min-width: 0;
  }}
  .path-item {{
    appearance: none;
    -webkit-appearance: none;
    text-align: left;
    width: 100%;
    border: 0;
    border-left: 2px solid transparent;
    background: transparent;
    color: var(--ink);
    border-radius: 0 8px 8px 0;
    padding: 9px 10px;
    cursor: pointer;
    touch-action: manipulation;
    transition: border-color 120ms ease;
  }}
  .path-item:hover {{ background: rgba(128, 128, 128, 0.08); }}
  .path-item.active {{
    background: var(--thumb-bg);
    border-left-color: var(--ink);
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
  }}
  .path-item-title {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    font-size: 13px;
    font-weight: 500;
  }}
  .path-item.active .path-item-title {{ font-weight: 600; }}
  .path-item-meta {{
    margin-top: 2px;
    font-size: 11.5px;
    color: var(--ink-tertiary);
    font-variant-numeric: tabular-nums;
  }}

  /* Filters Bar (Inside Sidebar / Sheet when All Issues Active) */
  .filters-bar {{
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin-bottom: 12px;
    padding-bottom: 12px;
    border-bottom: 1px solid var(--hairline);
  }}
  .filters-row {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 6px;
  }}
  .filters-bar select, .filters-bar input {{
    width: 100%;
    border: 1px solid var(--hairline-strong);
    background: var(--surface);
    color: var(--ink);
    border-radius: 7px;
    padding: 6px 8px;
    font-size: 12.5px;
    min-height: 32px;
    min-width: 0;
    max-width: 100%;
  }}
  .filter-search {{
    width: 100%;
    min-width: 0;
  }}

  /* Right Main Stage */
  .stage-pane {{
    height: 100vh;
    overflow-y: auto;
    background: var(--bg);
    min-width: 0;
    position: relative;
  }}
  .stage-inner {{
    width: 100%;
    max-width: var(--content-max);
    margin-left: auto;
    margin-right: auto;
    padding: 24px 36px 64px;
    min-width: 0;
  }}
  .app-shell.steps-overlay-mode .stage-inner {{
    margin-left: max(0px, calc(50vw - (var(--content-max) / 2) - var(--sidebar-w)));
    margin-right: auto;
  }}
  .stage-topbar {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    padding-bottom: 14px;
    margin-bottom: 22px;
    border-bottom: 1px solid var(--hairline);
  }}
  .stage-topbar-actions {{
    display: flex;
    align-items: center;
    gap: 6px;
  }}
  .detail-panel {{
    display: flex;
    flex-direction: column;
    gap: 28px;
    min-width: 0;
  }}
  .detail-panel > * {{ min-width: 0; }}
  .path-detail-header {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    min-width: 0;
  }}

  /* Exploration Steps Trail */
  .steps-trail {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px 10px;
    align-items: center;
  }}
  .step-chip {{
    display: inline-flex;
    flex-direction: column;
    gap: 1px;
    font-size: 13px;
    color: var(--ink);
    overflow-wrap: anywhere;
    word-break: break-word;
    min-width: 0;
  }}
  .step-chip-line {{
    display: inline-flex;
    align-items: baseline;
    gap: 6px;
  }}
  .step-num {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 18px;
    height: 18px;
    border-radius: 999px;
    background: var(--surface-subtle);
    border: 1px solid var(--hairline-strong);
    color: var(--ink-secondary);
    font-size: 11px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    flex: 0 0 auto;
  }}
  .step-sub {{
    font-size: 11.5px;
    color: var(--ink-tertiary);
    padding-left: 24px;
  }}
  .step-arrow {{
    color: var(--ink-tertiary);
    font-size: 13px;
    padding: 0 2px;
  }}

  /* Frameless Media & Wipe Comparison */
  .compare-section {{ min-width: 0; }}
  .compare-toolbar {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 10px;
  }}
  .compare-toolbar-right {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }}
  .ann-toggle-group {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    flex-wrap: wrap;
  }}
  .ann-toggle-btn.active {{
    background: var(--thumb-bg);
    border-color: var(--ink-tertiary);
    box-shadow: var(--thumb-shadow);
    font-weight: 600;
  }}
  .ann-toggle-dot {{
    width: 6px;
    height: 6px;
    border-radius: 999px;
    background: var(--ink-tertiary);
    flex: 0 0 auto;
  }}
  .ann-toggle-btn.active .ann-toggle-dot {{
    background: #f97316;
  }}
  .ann-toggle-dot-diff {{
    width: 8px;
    height: 8px;
    border-radius: 2px;
    border: 1.5px dashed var(--ink-tertiary);
    background: transparent;
    flex: 0 0 auto;
  }}
  .ann-toggle-btn.active .ann-toggle-dot-diff {{
    border-color: #0ea5e9;
    background: rgba(14, 165, 233, 0.30);
  }}
  .ann-audit-off .ann-src-audit,
  .ann-audit-off .ann-legend-audit-only {{
    display: none !important;
  }}
  .ann-diff-off .ann-src-diff,
  .ann-diff-off .ann-legend-diff-only {{
    display: none !important;
  }}
  .ann-audit-off.ann-diff-off .ann-layer,
  .ann-audit-off.ann-diff-off .ann-wipe-overlay-layer,
  .ann-audit-off.ann-diff-off .ann-legend {{
    display: none !important;
  }}
  .media-img-wrap {{
    position: relative;
    display: block;
  }}
  .video-canvas-wrap {{
    position: relative;
    width: 100%;
    max-width: 920px;
    margin: 0 auto;
  }}
  .ann-layer {{
    position: absolute;
    inset: 0;
    pointer-events: none;
    z-index: 4;
    overflow: hidden;
    border-radius: 10px;
  }}
  .ann-wipe-overlay-layer {{
    position: absolute;
    left: 0;
    top: 0;
    height: 100%;
    pointer-events: none;
    z-index: 6;
    overflow: hidden;
    border-radius: 10px;
  }}
  .ann-box {{
    position: absolute;
    border-radius: 6px;
    border: 2px solid #f97316;
    background: rgba(249, 115, 22, 0.10);
    box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.52), inset 0 0 0 1px rgba(255, 255, 255, 0.45);
    transition: opacity 120ms ease, box-shadow 120ms ease;
  }}
  .ann-box.ann-after {{
    border-color: #16a34a;
    background: rgba(22, 163, 74, 0.09);
  }}
  .ann-box.ann-src-diff {{
    border: 2px dashed #0ea5e9;
    background: rgba(14, 165, 233, 0.08);
    box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.45);
  }}
  .ann-box.highlighted {{
    box-shadow: 0 0 0 2px #ffffff, 0 0 0 4px #f97316;
    z-index: 2;
  }}
  .ann-box.ann-after.highlighted {{
    box-shadow: 0 0 0 2px #ffffff, 0 0 0 4px #16a34a;
  }}
  .ann-box.ann-src-diff.highlighted {{
    box-shadow: 0 0 0 2px #ffffff, 0 0 0 4px #0ea5e9;
    z-index: 2;
  }}
  .ann-box.dimmed {{
    opacity: 0.28;
  }}
  .ann-badge {{
    position: absolute;
    top: -10px;
    left: -2px;
    min-width: 18px;
    height: 18px;
    padding: 0 5px;
    border-radius: 999px;
    background: #f97316;
    color: #ffffff;
    font-size: 11px;
    font-weight: 700;
    line-height: 1;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.42);
  }}
  .ann-box.ann-after .ann-badge {{
    background: #16a34a;
  }}
  .ann-box.ann-src-diff .ann-badge {{
    border-radius: 5px;
    background: #0284c7;
  }}
  .ann-box.ann-top-edge .ann-badge {{
    top: 100%;
    left: -2px;
    margin-top: 3px;
  }}
  .ann-legend {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    max-width: 920px;
    margin: 8px auto 0;
  }}
  .ann-chip {{
    appearance: none;
    -webkit-appearance: none;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 9px;
    border-radius: 999px;
    border: 1px solid var(--hairline-strong);
    background: var(--surface);
    color: var(--ink-secondary);
    font-size: 12px;
    cursor: pointer;
    touch-action: manipulation;
    text-align: left;
  }}
  .ann-chip:hover,
  .ann-chip.highlighted {{
    color: var(--ink);
    border-color: var(--ink-tertiary);
    background: var(--surface-subtle);
  }}
  .ann-chip-num {{
    width: 16px;
    height: 16px;
    border-radius: 999px;
    background: #f97316;
    color: #ffffff;
    font-size: 10.5px;
    font-weight: 700;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    flex: 0 0 auto;
  }}
  .ann-chip.ann-after .ann-chip-num {{
    background: #16a34a;
  }}
  .ann-chip.ann-src-diff .ann-chip-num {{
    border-radius: 4px;
    background: #0284c7;
    width: auto;
    min-width: 18px;
    padding: 0 5px;
  }}
  .ann-src-tag {{
    font-size: 10px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--ink-tertiary);
    padding-left: 2px;
  }}
  .wipe-stage {{
    position: relative;
    width: 100%;
    max-width: 920px;
    margin: 0 auto;
    overflow: hidden;
    border-radius: 10px;
    border: 1px solid var(--hairline);
    background: var(--surface);
    touch-action: pan-y;
    user-select: none;
    -webkit-user-select: none;
  }}
  .wipe-stage img.base-img {{
    position: relative;
    z-index: 1;
    display: block;
    width: 100%;
    height: auto;
    cursor: zoom-in;
    user-select: none;
    -webkit-user-select: none;
    -webkit-user-drag: none;
  }}
  .wipe-overlay {{
    position: absolute;
    inset: 0;
    overflow: hidden;
    pointer-events: none;
    z-index: 5;
  }}
  .wipe-overlay img {{
    display: block;
    width: 100%;
    max-width: none;
    height: auto;
    pointer-events: none;
    user-select: none;
    -webkit-user-select: none;
    -webkit-user-drag: none;
  }}
  .wipe-divider {{
    position: absolute;
    top: 0;
    bottom: 0;
    width: 32px;
    margin-left: -16px;
    background: transparent;
    pointer-events: auto;
    cursor: ew-resize;
    touch-action: none;
    z-index: 12;
  }}
  .wipe-divider::before {{
    content: "";
    position: absolute;
    top: 0;
    bottom: 0;
    left: 50%;
    width: 1.5px;
    transform: translateX(-50%);
    background: rgba(255, 255, 255, 0.94);
    box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.24), 0 0 10px rgba(0, 0, 0, 0.16);
    pointer-events: none;
  }}
  .wipe-divider::after {{
    content: "\\2194";
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    width: 32px;
    height: 32px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.96);
    color: #18181b;
    border: 1px solid rgba(24, 24, 27, 0.18);
    box-shadow: 0 3px 12px rgba(0, 0, 0, 0.28);
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 13px;
    font-weight: 700;
    line-height: 1;
    cursor: ew-resize;
    transition: transform 140ms cubic-bezier(0.2, 0.9, 0.2, 1), box-shadow 140ms ease;
  }}
  .wipe-divider:hover::after {{
    transform: translate(-50%, -50%) scale(1.08);
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.34);
  }}
  .wipe-stage.is-scrubbing,
  .wipe-stage.is-scrubbing img.base-img {{
    cursor: ew-resize !important;
  }}
  .wipe-stage.is-scrubbing .wipe-divider::after {{
    transform: translate(-50%, -50%) scale(0.96);
  }}
  .wipe-range {{
    width: 100%;
    max-width: 920px;
    min-height: 32px;
    display: block;
    margin: 8px auto 0 auto;
    accent-color: var(--ink);
    cursor: ew-resize;
  }}
  .wipe-range::-webkit-slider-thumb {{
    width: 20px;
    height: 20px;
    border-radius: 999px;
    cursor: ew-resize;
  }}
  .wipe-range::-moz-range-thumb {{
    width: 20px;
    height: 20px;
    border-radius: 999px;
    border: 0;
    cursor: ew-resize;
  }}
  .wipe-captions {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    gap: 4px 12px;
    max-width: 920px;
    margin: 2px auto 0 auto;
    font-size: 12px;
    color: var(--ink-tertiary);
  }}
  .side-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(260px, 100%), 1fr));
    gap: 14px;
  }}
  .side-grid.phys-bounded {{
    grid-template-columns: repeat(2, minmax(0, var(--side-col-max, 1fr)));
    justify-content: center;
  }}
  .entrance-single-wrap {{
    width: 100%;
    max-width: 920px;
    margin: 0 auto;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 6px;
  }}
  .entrance-single-frame {{
    display: block;
    width: 100%;
    max-width: 100%;
    height: auto;
    border-radius: 10px;
    border: 1px solid var(--hairline);
    cursor: zoom-in;
    user-select: none;
    -webkit-user-select: none;
    -webkit-user-drag: none;
  }}
  .media-frame {{
    min-width: 0;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  .media-frame-label {{
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    color: var(--ink-tertiary);
    margin-bottom: 6px;
  }}
  .media-frame img, .video-stage video {{
    display: block;
    width: 100%;
    max-width: 100%;
    height: auto;
    border-radius: 10px;
    border: 1px solid var(--hairline);
    cursor: zoom-in;
  }}
  .media-frame img {{
    user-select: none;
    -webkit-user-select: none;
    -webkit-user-drag: none;
  }}
  .video-stage video {{
    cursor: default;
    background: #000;
    max-width: 920px;
    margin: 0 auto;
  }}
  .video-controls {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    max-width: 920px;
    margin: 10px auto 0;
  }}

  /* Issues Stream */
  .issues-list {{
    display: flex;
    flex-direction: column;
    gap: 24px;
  }}
  .defect-entry {{
    display: flex;
    flex-direction: column;
    gap: 14px;
    padding-top: 24px;
    border-top: 1px solid var(--hairline);
    min-width: 0;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  .defect-entry:first-child {{
    padding-top: 0;
    border-top: 0;
  }}
  .defect-entry > * {{ min-width: 0; }}
  .defect-header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-start;
    gap: 8px 16px;
  }}
  .defect-header-main {{
    min-width: 0;
    flex: 1 1 260px;
  }}
  .defect-header-aside {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
  }}
  .notes-grid {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 14px 24px;
  }}
  .note-block {{
    border-left: 2px solid var(--hairline-strong);
    padding-left: 12px;
    min-width: 0;
    font-size: 13.5px;
    color: var(--ink-secondary);
  }}
  .what-changed-block {{
    border-left: 3px solid var(--route);
    background: var(--surface-subtle);
    border-radius: 0 8px 8px 0;
    padding: 12px 14px;
    min-width: 0;
  }}
  .what-changed-list {{
    margin: 6px 0 0 0;
    padding-left: 18px;
    display: flex;
    flex-direction: column;
    gap: 6px;
    font-size: 13.5px;
    line-height: 1.55;
    color: var(--ink);
  }}
  .observed-issue-copy {{
    margin-top: 6px;
    font-size: 13.5px;
    line-height: 1.55;
    color: var(--ink-secondary);
  }}
  .impl-details {{
    border: 1px solid var(--hairline);
    border-radius: 8px;
    padding: 8px 12px;
    background: var(--surface-subtle);
  }}
  .impl-details summary {{
    font-weight: 500;
    user-select: none;
  }}
  .impl-details-body {{
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--hairline);
    display: flex;
    flex-direction: column;
    gap: 8px;
    font-size: 12.5px;
    color: var(--ink-secondary);
  }}
  .fix-summary {{
    font-size: 12.5px;
    color: var(--ink-secondary);
  }}
  .fix-summary strong {{ color: var(--ink); font-weight: 600; }}
  .changed-files {{
    font-size: 12.5px;
    color: var(--ink-tertiary);
  }}
  .changed-files summary {{
    cursor: pointer;
    color: var(--ink-secondary);
  }}
  .changed-files-list {{
    margin: 6px 0 0 0;
    padding-left: 18px;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  .empty-state {{
    padding: 36px 12px;
    color: var(--ink-secondary);
    text-align: center;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 12px;
  }}

  /* Full-Canvas & Picture-in-Picture Interactive Map View */
  .map-view {{
    height: 100%;
    display: flex;
    flex-direction: column;
    min-width: 0;
    background: var(--surface-subtle);
  }}
  .pip-resize-handle {{
    display: none;
  }}
  .map-view.pip {{
    position: fixed;
    right: 24px;
    bottom: 24px;
    width: 400px;
    height: 256px;
    z-index: 400;
    border-radius: 12px;
    background: var(--surface);
    border: 1px solid var(--hairline-strong);
    box-shadow: 0 14px 40px rgba(0, 0, 0, 0.28), 0 0 0 1px rgba(255, 255, 255, 0.06);
    overflow: hidden;
  }}
  .map-view.pip .pip-resize-handle {{
    display: block;
    position: absolute;
    touch-action: none;
  }}
  .map-view.pip .pip-resize-nw {{
    left: 0;
    top: 0;
    width: 18px;
    height: 18px;
    cursor: nwse-resize;
    z-index: 20;
  }}
  .map-view.pip .pip-resize-nw::after {{
    content: "";
    position: absolute;
    left: 5px;
    top: 5px;
    width: 7px;
    height: 7px;
    border-top: 2px solid var(--ink-tertiary);
    border-left: 2px solid var(--ink-tertiary);
    border-radius: 1px 0 0 0;
    opacity: 0.85;
    pointer-events: none;
  }}
  .map-view.pip .pip-resize-w {{
    left: 0;
    top: 18px;
    bottom: 0;
    width: 8px;
    cursor: ew-resize;
    z-index: 15;
  }}
  .map-view.pip .pip-resize-n {{
    left: 18px;
    right: 0;
    top: 0;
    height: 8px;
    cursor: ns-resize;
    z-index: 15;
  }}
  .map-view.pip .map-toolbar {{
    padding: 6px 10px 6px 22px;
    gap: 6px;
    flex-wrap: nowrap;
  }}
  .map-view.pip .map-toolbar .section-heading {{
    font-size: 12px;
  }}
  .map-view.pip #map-path-select,
  .map-view.pip #map-zoom-out,
  .map-view.pip #map-zoom-in,
  .map-view.pip #map-pip-btn,
  .map-view.pip .map-hint-float,
  .map-view.pip .map-legend-float {{
    display: none;
  }}
  .map-view.pip.pip-wide #map-zoom-out,
  .map-view.pip.pip-wide #map-zoom-in {{
    display: inline-flex;
  }}
  .map-view.pip .map-scale-btn {{
    padding: 3px 7px;
    font-size: 11px;
    min-height: 26px;
  }}
  .map-view.pip .map-expand-btn {{
    padding: 3px 8px;
    font-size: 11px;
    min-height: 26px;
    gap: 4px;
    border-radius: 6px;
  }}
  .map-view.pip .icon-btn {{
    width: 26px;
    height: 26px;
    border-radius: 6px;
  }}
  .map-view.fullscreen {{
    position: relative;
    height: 100%;
    width: 100%;
    border-radius: 0;
    border: 0;
    box-shadow: none;
  }}
  .map-view.fullscreen #map-expand-btn {{
    display: none;
  }}
  .app-shell.has-pip .stage-inner {{
    padding-bottom: var(--pip-clearance, 296px);
  }}
  .map-scale-btn {{
    font-variant-numeric: tabular-nums;
    min-width: 50px;
  }}
  .map-toolbar {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    padding: 12px 18px;
    background: var(--bg);
    border-bottom: 1px solid var(--hairline);
  }}
  .map-toolbar-left {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }}
  .map-toolbar-right {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
  }}
  .map-toolbar select {{
    border: 1px solid var(--hairline-strong);
    background: var(--surface);
    color: var(--ink);
    border-radius: 7px;
    padding: 5px 8px;
    font-size: 12.5px;
    max-width: 240px;
  }}
  .map-viewport {{
    flex: 1;
    position: relative;
    overflow: hidden;
    cursor: grab;
    touch-action: none;
    user-select: none;
    -webkit-user-select: none;
    background-color: var(--surface-subtle);
    background-image: radial-gradient(circle, var(--hairline-strong) 1px, transparent 1px);
    background-size: 24px 24px;
  }}
  .map-viewport.dragging {{ cursor: grabbing; }}
  .map-stage-transform {{
    position: absolute;
    left: 0;
    top: 0;
    transform-origin: 0 0;
    will-change: transform;
  }}
  .map-mobile-meta,
  .map-mobile-actions,
  .map-mobile-legend-popover,
  .map-node-sheet {{
    display: none;
  }}
  #exploration-svg {{ display: block; }}
  .map-node.map-node-pressing rect {{
    opacity: 0.82;
  }}
  .map-view,
  .map-viewport,
  .map-stage-transform,
  #exploration-svg,
  #exploration-svg * {{
    touch-action: none;
  }}
  .map-toolbar,
  .map-toolbar *,
  .mobile-dock,
  .mobile-dock *,
  .map-node-sheet,
  .map-node-sheet *,
  .map-mobile-legend-popover,
  .map-mobile-legend-popover * {{
    touch-action: manipulation;
  }}
  .map-hint-float {{
    position: absolute;
    left: 16px;
    bottom: 16px;
    padding: 5px 10px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--bg) 88%, transparent);
    border: 1px solid var(--hairline);
    font-size: 11.5px;
    color: var(--ink-secondary);
    pointer-events: none;
  }}
  .map-legend-float {{
    position: absolute;
    right: 16px;
    bottom: 16px;
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 5px 11px;
    border-radius: 8px;
    background: color-mix(in srgb, var(--bg) 90%, transparent);
    border: 1px solid var(--hairline);
    font-size: 11px;
    color: var(--ink-secondary);
    pointer-events: none;
  }}
  .map-legend-item {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    white-space: nowrap;
  }}
  .map-legend-swatch {{
    width: 18px;
    height: 2px;
    display: inline-block;
  }}
  .map-legend-swatch.solid {{
    background: var(--ink-secondary);
  }}
  .map-legend-swatch.direct {{
    background: repeating-linear-gradient(90deg, var(--ink-secondary) 0 5px, transparent 5px 8px);
  }}
  .map-legend-swatch.ret {{
    background: repeating-linear-gradient(90deg, var(--return-edge) 0 2.5px, transparent 2.5px 5px);
  }}
  @media (max-width: 520px) {{
    .map-legend-float {{
      display: none;
    }}
  }}

  /* Mobile Topbar & Thumb Dock (Hidden on Desktop) */
  .mobile-topbar, .mobile-dock, .drawer-backdrop, .sheet-close-btn {{
    display: none;
  }}

  /* Modals (Session Info & Lightbox) */
  .modal-overlay {{
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.52);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 16px;
    z-index: 9500;
  }}
  .modal-dialog {{
    width: 100%;
    max-width: 440px;
    background: var(--bg);
    border: 1px solid var(--hairline-strong);
    border-radius: 14px;
    padding: 18px 20px;
    box-shadow: 0 18px 48px rgba(0, 0, 0, 0.32);
    display: flex;
    flex-direction: column;
    gap: 14px;
  }}
  .modal-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
  }}
  .info-grid {{
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
    padding: 12px 0;
    border-top: 1px solid var(--hairline);
    border-bottom: 1px solid var(--hairline);
  }}
  .info-val {{
    font-size: 18px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    margin-top: 2px;
  }}
  .info-meta {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    font-size: 12.5px;
    color: var(--ink-secondary);
  }}
  .cal-section {{
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .cal-presets {{
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }}
  .cal-presets .btn.active {{
    background: var(--thumb-bg);
    border-color: var(--route);
    box-shadow: 0 0 0 1px var(--route);
    font-weight: 600;
  }}
  .cal-card-ruler {{
    height: 44px;
    max-width: 100%;
    border-radius: 8px;
    border: 2px solid var(--route);
    background: var(--surface);
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 10px;
    font-size: 11.5px;
    font-variant-numeric: tabular-nums;
  }}
  .cal-slider {{
    width: 100%;
    accent-color: var(--route);
  }}
  .cal-actions {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding-top: 6px;
    border-top: 1px solid var(--hairline);
  }}

  body.lightbox-open,
  body.map-fullscreen-open {{
    overflow: hidden;
    overscroll-behavior: none;
  }}
  body.drawer-scroll-lock {{
    position: fixed;
    left: 0;
    right: 0;
    width: 100%;
    overflow: hidden !important;
    overscroll-behavior: none;
  }}
  .app-shell.overlay-pane-lock .stage-pane {{
    overflow: hidden !important;
  }}
  .steps-drawer,
  .steps-drawer-list,
  .nav-drawer,
  .nav-scroll {{
    overscroll-behavior: contain;
    -webkit-overflow-scrolling: touch;
  }}
  .lightbox {{
    position: fixed;
    inset: 0;
    background: rgba(12, 12, 16, 0.76);
    backdrop-filter: blur(22px) saturate(135%);
    -webkit-backdrop-filter: blur(22px) saturate(135%);
    display: flex !important;
    flex-direction: column;
    opacity: 1;
    visibility: visible;
    pointer-events: auto;
    overscroll-behavior: contain;
    touch-action: none;
    z-index: 9999;
    transition: opacity 220ms cubic-bezier(0.22, 1, 0.36, 1), visibility 0s linear 0s;
  }}
  .lightbox.hidden {{
    display: flex !important;
    opacity: 0;
    visibility: hidden;
    pointer-events: none;
    transition: opacity 200ms cubic-bezier(0.32, 0, 0.67, 0), visibility 0s linear 200ms;
  }}
  .lightbox-header {{
    flex: 0 0 auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: calc(12px + env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) 8px max(16px, env(safe-area-inset-left));
    background: transparent;
    color: #f4f4f5;
    pointer-events: none;
    z-index: 2;
  }}
  .lightbox-title-pill {{
    pointer-events: auto;
    display: inline-flex;
    align-items: center;
    max-width: min(440px, 56vw);
    min-height: 36px;
    padding: 0 14px;
    border-radius: 999px;
    background: rgba(24, 24, 29, 0.76);
    backdrop-filter: blur(16px);
    -webkit-backdrop-filter: blur(16px);
    border: 1px solid rgba(255, 255, 255, 0.14);
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.32);
    min-width: 0;
  }}
  .lightbox-caption {{
    font-size: 13px;
    font-weight: 500;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    min-width: 0;
  }}
  .lightbox-header-actions {{
    pointer-events: auto;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px;
    border-radius: 999px;
    background: rgba(24, 24, 29, 0.76);
    backdrop-filter: blur(16px);
    -webkit-backdrop-filter: blur(16px);
    border: 1px solid rgba(255, 255, 255, 0.14);
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.32);
    flex: 0 0 auto;
  }}
  .lb-seg {{
    display: inline-flex;
    align-items: center;
    gap: 2px;
    padding: 2px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid rgba(255, 255, 255, 0.10);
  }}
  .lb-seg-btn {{
    appearance: none;
    -webkit-appearance: none;
    border: 0;
    background: transparent;
    color: rgba(244, 244, 245, 0.74);
    min-height: 28px;
    padding: 0 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    touch-action: manipulation;
  }}
  .lb-seg-btn.active {{
    background: rgba(255, 255, 255, 0.94);
    color: #18181b;
    font-weight: 600;
  }}
  .lightbox-viewport {{
    flex: 1 1 auto;
    position: relative;
    overflow: hidden;
    touch-action: none;
    user-select: none;
    -webkit-user-select: none;
    cursor: grab;
  }}
  .lightbox-viewport.dragging {{
    cursor: grabbing;
  }}
  .lightbox-transform {{
    position: absolute;
    left: 0;
    top: 0;
    transform-origin: 0 0;
    will-change: transform;
  }}
  .lightbox-stage {{
    position: relative;
    display: block;
    border-radius: 12px;
    overflow: hidden;
    box-shadow: 0 20px 60px rgba(0, 0, 0, 0.52), 0 0 0 1px rgba(255, 255, 255, 0.14);
  }}
  .lightbox-stage img {{
    display: block;
    width: 100%;
    height: 100%;
    max-width: none;
    max-height: none;
    pointer-events: none;
    user-select: none;
    -webkit-user-drag: none;
  }}
  .lightbox-footer {{
    flex: 0 0 auto;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 8px max(16px, env(safe-area-inset-right)) calc(14px + env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
    background: transparent;
    pointer-events: none;
    z-index: 2;
  }}
  .lightbox-hud-pill {{
    pointer-events: auto;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 6px;
    border-radius: 999px;
    background: rgba(24, 24, 29, 0.78);
    backdrop-filter: blur(16px);
    -webkit-backdrop-filter: blur(16px);
    border: 1px solid rgba(255, 255, 255, 0.14);
    box-shadow: 0 8px 28px rgba(0, 0, 0, 0.36);
  }}
  .lb-btn {{
    appearance: none;
    -webkit-appearance: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    min-height: 32px;
    padding: 0 11px;
    border-radius: 999px;
    border: 1px solid transparent;
    background: transparent;
    color: #f4f4f5;
    font-size: 12.5px;
    font-weight: 500;
    cursor: pointer;
    touch-action: manipulation;
    white-space: nowrap;
  }}
  .lb-btn:hover {{
    background: rgba(255, 255, 255, 0.12);
    border-color: rgba(255, 255, 255, 0.16);
  }}
  .lb-btn.active {{
    background: rgba(255, 255, 255, 0.18);
    border-color: rgba(255, 255, 255, 0.28);
    font-weight: 600;
  }}
  .lb-icon-btn {{
    width: 32px;
    padding: 0;
    font-size: 18px;
    line-height: 1;
  }}
  .lb-scale-btn {{
    min-width: 56px;
    font-variant-numeric: tabular-nums;
  }}
  .lb-close-pill {{
    display: none;
  }}
  @media (prefers-reduced-motion: reduce) {{
    .lightbox, .lightbox.hidden {{
      transition: none !important;
    }}
  }}

  /* Compact Desktop / Half-Screen Viewport */
  @media (min-width: 701px) and (max-width: 1024px) {{
    :root {{
      --sidebar-w: 250px;
    }}
    .stage-inner {{
      padding: 20px 24px 64px;
    }}
    .app-shell.has-pip .stage-inner {{
      padding-bottom: var(--pip-clearance, 246px);
    }}
    .map-view.pip {{
      width: 320px;
      height: 210px;
      right: 16px;
      bottom: 16px;
    }}
  }}

  /* Mobile Single-Task Focus + Bottom Thumb Dock */
  @media (max-width: 700px), (max-height: 500px) and (pointer: coarse) {{
    .lightbox-footer {{
      justify-content: space-between;
    }}
    .lb-btn {{
      min-height: 40px;
    }}
    .lb-icon-btn {{
      width: 40px;
    }}
    .lb-close-pill {{
      display: inline-flex;
      margin-left: auto;
      padding: 0 14px;
    }}
    .app-shell {{
      display: block;
      height: auto;
      min-height: 100dvh;
      width: 100%;
      overflow: visible;
    }}
    .mobile-topbar {{
      position: sticky;
      top: 0;
      z-index: 200;
      height: 50px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 0 max(14px, env(safe-area-inset-left)) 0 max(14px, env(safe-area-inset-right));
      border-bottom: 1px solid var(--hairline);
      background: color-mix(in srgb, var(--bg) 88%, transparent);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
    }}
    .mobile-topbar-left {{
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
      overflow: hidden;
    }}
    .hub-back-mobile {{
      flex: 0 0 auto;
      width: 28px;
      height: 28px;
      padding: 0;
      text-decoration: none;
      font-size: 14px;
    }}
    .mobile-app-name {{
      font-size: 15px;
      font-weight: 650;
      letter-spacing: -0.02em;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }}
    .mobile-topbar-meta {{
      font-size: 12px;
      color: var(--ink-secondary);
      white-space: nowrap;
      font-variant-numeric: tabular-nums;
    }}
    .mobile-topbar-actions {{
      display: flex;
      align-items: center;
      gap: 6px;
      flex: 0 0 auto;
    }}
    .stage-pane {{
      height: auto;
      overflow: visible;
      padding-bottom: calc(74px + env(safe-area-inset-bottom));
    }}
    .stage-inner {{
      max-width: none;
      margin-left: 0;
      margin-right: 0;
      padding: 16px max(16px, env(safe-area-inset-left)) 20px max(16px, env(safe-area-inset-right));
    }}
    .stage-topbar {{ display: none; }}
    .mobile-dock {{
      position: fixed;
      left: 0;
      right: 0;
      bottom: 0;
      z-index: 700;
      display: block;
      padding: 8px max(12px, env(safe-area-inset-right)) calc(8px + env(safe-area-inset-bottom)) max(12px, env(safe-area-inset-left));
      border-top: 1px solid var(--hairline);
      background: var(--bg);
    }}
    .dock-review-grid {{
      display: grid;
      grid-template-columns: 44px minmax(0, 1fr) 44px 44px;
      gap: 8px;
      align-items: center;
      width: 100%;
    }}
    .dock-map-grid {{
      display: grid;
      grid-template-columns: 40px 64px 40px minmax(0, 1fr);
      gap: 8px;
      align-items: center;
      width: 100%;
    }}
    .dock-btn {{
      height: 40px;
      padding: 0;
      border-radius: 10px;
      font-size: 16px;
    }}
    .dock-scale-btn {{
      height: 40px;
      padding: 0 6px;
      border-radius: 10px;
      font-size: 12.5px;
      font-variant-numeric: tabular-nums;
    }}
    .dock-back-btn {{
      height: 40px;
      width: 100%;
      padding: 0 12px;
      border-radius: 10px;
      font-size: 13px;
      font-weight: 600;
    }}
    .dock-picker {{
      height: 40px;
      width: 100%;
      padding: 0 12px;
      border-radius: 10px;
      justify-content: space-between;
      font-size: 13px;
      min-width: 0;
    }}
    .dock-picker-text {{
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      min-width: 0;
    }}
    .drawer-backdrop {{
      display: block;
      position: fixed;
      inset: 0;
      z-index: 450;
      background: rgba(0, 0, 0, 0.45);
    }}
    .nav-drawer {{
      display: none;
      position: fixed;
      left: 0;
      right: 0;
      bottom: 0;
      height: auto;
      max-height: 82dvh;
      z-index: 500;
      border-right: 0;
      border-top: 1px solid var(--hairline-strong);
      border-radius: 16px 16px 0 0;
      background: var(--bg);
      box-shadow: 0 -12px 36px rgba(0, 0, 0, 0.30);
      padding-bottom: env(safe-area-inset-bottom);
    }}
    .nav-drawer.open {{
      display: flex;
    }}
    .steps-drawer,
    .app-shell.steps-overlay-mode .steps-drawer {{
      display: none;
      position: fixed;
      top: 0;
      right: 0;
      bottom: 0;
      left: auto;
      width: min(360px, 88vw);
      height: auto;
      z-index: 550;
      border-left: 1px solid var(--hairline-strong);
      background: var(--bg);
      box-shadow: -12px 0 36px rgba(0, 0, 0, 0.32);
      padding-top: env(safe-area-inset-top);
      padding-bottom: calc(64px + env(safe-area-inset-bottom));
    }}
    .steps-drawer.open,
    .app-shell.steps-overlay-mode .steps-drawer.open {{
      display: flex;
    }}
    .side-grid.phys-bounded {{
      grid-template-columns: minmax(0, 1fr);
    }}
    .sheet-grab {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 12px 16px 8px;
      border-bottom: 1px solid var(--hairline);
    }}
    .sheet-grab-title {{
      font-size: 14px;
      font-weight: 600;
    }}
    .sheet-close-btn {{ display: inline-flex; }}
    .sidebar-head, #nav-map-btn {{ display: none; }}
    .sidebar-controls {{ padding: 10px 14px; }}
    .sidebar-scroll {{ padding: 10px 14px 20px; }}
    .filters-bar select, .filters-bar input {{
      min-height: 38px;
      font-size: 16px;
    }}
    .app-shell.has-pip .stage-inner {{
      padding-bottom: 20px;
    }}
    .map-view,
    .map-view.pip,
    .map-view.fullscreen {{
      position: fixed;
      inset: 0;
      width: auto;
      height: auto;
      border-radius: 0;
      border: 0;
      box-shadow: none;
      z-index: 600;
      padding-top: env(safe-area-inset-top);
      padding-bottom: calc(57px + env(safe-area-inset-bottom));
    }}
    .map-view .map-toolbar {{
      height: 50px;
      padding: 0 max(14px, env(safe-area-inset-left)) 0 max(14px, env(safe-area-inset-right));
      flex-wrap: nowrap;
      border-bottom: 1px solid var(--hairline);
      background: color-mix(in srgb, var(--bg) 88%, transparent);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
    }}
    .map-view .map-toolbar .section-heading {{
      font-size: 15px;
      font-weight: 650;
      letter-spacing: -0.02em;
      white-space: nowrap;
      flex: 0 0 auto;
    }}
    .map-view .map-toolbar-left {{
      flex: 1 1 auto;
      min-width: 0;
      flex-wrap: nowrap;
      gap: 8px;
      overflow: hidden;
    }}
    .map-view .map-toolbar-right {{
      display: none;
    }}
    .map-view #map-path-select {{
      display: none;
    }}
    .map-view .map-mobile-meta {{
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-size: 12px;
      color: var(--ink-secondary);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      font-variant-numeric: tabular-nums;
    }}
    .map-view .map-mobile-actions {{
      display: flex;
      align-items: center;
      gap: 6px;
      flex: 0 0 auto;
    }}
    .map-view .map-mobile-actions .icon-btn {{
      width: 30px;
      height: 30px;
      border-radius: 8px;
    }}
    .map-view .map-mobile-legend-popover {{
      display: flex;
      flex-direction: column;
      gap: 8px;
      position: absolute;
      top: 10px;
      right: max(12px, env(safe-area-inset-right));
      z-index: 35;
      width: min(272px, calc(100% - 24px));
      padding: 12px 14px;
      border-radius: 12px;
      border: 1px solid var(--hairline-strong);
      background: color-mix(in srgb, var(--bg) 94%, transparent);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.24);
      font-size: 12px;
      color: var(--ink-secondary);
    }}
    .map-view .map-mobile-legend-gestures {{
      padding-top: 8px;
      border-top: 1px solid var(--hairline);
      display: flex;
      flex-direction: column;
      gap: 4px;
      font-size: 11.5px;
      color: var(--ink-tertiary);
    }}
    .map-view .map-node-sheet {{
      display: flex;
      flex-direction: column;
      gap: 10px;
      position: absolute;
      left: max(12px, env(safe-area-inset-left));
      right: max(12px, env(safe-area-inset-right));
      bottom: 12px;
      z-index: 30;
      padding: 12px 14px;
      border-radius: 12px;
      border: 1px solid var(--hairline-strong);
      background: color-mix(in srgb, var(--surface) 94%, transparent);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.24);
      transition: transform 200ms cubic-bezier(0.2, 0.9, 0.25, 1), opacity 160ms ease;
    }}
    .map-view .map-node-sheet.sheet-hidden {{
      transform: translateY(14px);
      opacity: 0;
      pointer-events: none;
    }}
    .map-sheet-head {{
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 10px;
    }}
    .map-sheet-head-main {{
      min-width: 0;
      flex: 1 1 auto;
    }}
    .map-sheet-title {{
      margin: 2px 0 0;
      font-size: 15px;
      font-weight: 600;
      letter-spacing: -0.015em;
      color: var(--ink);
      line-height: 1.3;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }}
    .map-sheet-close {{
      width: 28px;
      height: 28px;
      border-radius: 7px;
    }}
    .map-sheet-route {{
      border-left: 2px solid var(--route);
      background: var(--surface-subtle);
      border-radius: 0 7px 7px 0;
      padding: 7px 10px;
      font-size: 12.5px;
      font-weight: 500;
      color: var(--ink);
      line-height: 1.35;
      overflow: hidden;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
    }}
    .map-sheet-actions {{
      display: flex;
      align-items: center;
      gap: 8px;
    }}
    .map-sheet-actions .btn {{
      min-height: 36px;
      padding: 6px 12px;
    }}
    .map-sheet-actions .btn-ink {{
      flex: 1 1 auto;
    }}
    .map-view .pip-resize-handle {{
      display: none !important;
    }}
    .map-view .map-hint-float {{
      display: none;
    }}
  }}

  @media (max-width: 640px) {{
    h2 {{ font-size: 19px; }}
    h3 {{ font-size: 15px; }}
    .detail-panel {{ gap: 22px; }}
    .steps-trail {{
      flex-direction: column;
      align-items: stretch;
      gap: 10px;
      border-left: 1px solid var(--hairline-strong);
      margin-left: 8px;
      padding-left: 14px;
    }}
    .step-arrow {{ display: none; }}
    .compare-toolbar {{
      flex-direction: column;
      align-items: flex-start;
    }}
    .compare-toolbar .segmented-sm {{ width: 100%; display: grid; grid-template-columns: 1fr 1fr; }}
    .compare-toolbar .seg-btn {{ text-align: center; }}
    .side-grid, .notes-grid {{
      grid-template-columns: minmax(0, 1fr);
      gap: 12px;
    }}
    .lightbox {{ padding: 12px; }}
  }}
  @media (max-width: 360px) {{
    .filters-row {{ grid-template-columns: minmax(0, 1fr); }}
  }}
</style>
</head>
<body>
  <header class="mobile-topbar" id="mobile-topbar"></header>

  <div class="app-shell">
    <div id="drawer-backdrop" class="drawer-backdrop hidden"></div>

    <aside class="nav-drawer" id="nav-drawer" aria-label="Report Navigation">
      <div class="sheet-grab">
        <span class="sheet-grab-title">Navigate Report</span>
        <button id="sheet-close-btn" class="btn icon-btn sheet-close-btn" type="button" aria-label="Close navigation">&times;</button>
      </div>
      <div class="sidebar-head" id="sidebar-head"></div>
      <div class="sidebar-controls">
        <button id="nav-map-btn" class="map-trigger-btn" type="button">
          <span class="map-trigger-left">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="3 6 9 3 15 6 21 3 21 18 15 21 9 18 3 21"/><line x1="9" y1="3" x2="9" y2="18"/><line x1="15" y1="6" x2="15" y2="21"/></svg>
            <span>Exploration Map</span>
          </span>
          <span class="map-trigger-count" id="nav-map-count"></span>
        </button>
        <div class="segmented" role="tablist" aria-label="Report Navigation Mode">
          <button id="mode-round-btn" class="seg-btn active" type="button" role="tab" aria-selected="true">By Round</button>
          <button id="mode-path-btn" class="seg-btn" type="button" role="tab" aria-selected="false">By Path</button>
          <button id="mode-issues-btn" class="seg-btn" type="button" role="tab" aria-selected="false">All Issues</button>
        </div>
      </div>
      <div class="sidebar-scroll">
        <div id="nav-round-section">
          <div class="round-filter-bar" id="round-filter-bar">
            <div class="round-filter-chips" role="group" aria-label="Filter rounds">
              <button id="round-filter-refined" class="round-chip active" type="button">Refined</button>
              <button id="round-filter-all" class="round-chip" type="button">All</button>
            </div>
            <span class="round-kbd-hint" title="Use Up and Down arrow keys to step across items">&uarr;/&darr;</span>
          </div>
          <div class="path-list" id="round-sidebar"></div>
        </div>
        <div id="nav-path-section" class="hidden">
          <div class="path-list" id="path-sidebar"></div>
        </div>
        <div id="nav-issues-section" class="hidden">
          <div class="filters-bar">
            <input id="filter-search" class="filter-search" type="search" placeholder="Search issues..." />
            <div class="filters-row">
              <select id="filter-category" aria-label="Filter by category">
                <option value="all">All Categories</option>
                <option value="static">Static</option>
                <option value="motion">Motion</option>
              </select>
              <select id="filter-status" aria-label="Filter by status">
                <option value="all">All Statuses</option>
                <option value="fixed">Fixed</option>
                <option value="open">Open</option>
                <option value="deferred">Deferred</option>
              </select>
            </div>
            <select id="filter-round" aria-label="Filter by round">
              <option value="all">All Rounds</option>
            </select>
            <select id="filter-path" aria-label="Filter by exploration path">
              <option value="all">All Exploration Paths</option>
            </select>
          </div>
          <div class="path-list" id="issues-nav-list"></div>
        </div>
      </div>
    </aside>

    <main class="stage-pane" id="stage-pane">
      <div id="review-view" class="stage-inner">
        <div class="stage-topbar" id="stage-topbar"></div>
        <div id="stage-review-content"></div>
      </div>

      <section id="map-view" class="map-view hidden" aria-label="Exploration Map">
        <div class="pip-resize-handle pip-resize-nw" data-pip-resize="nw" title="Drag corner to resize map"></div>
        <div class="pip-resize-handle pip-resize-w" data-pip-resize="w" title="Drag edge to resize width"></div>
        <div class="pip-resize-handle pip-resize-n" data-pip-resize="n" title="Drag edge to resize height"></div>
        <div class="map-toolbar">
          <div class="map-toolbar-left">
            <span class="section-heading" style="margin:0;">Exploration Map</span>
            <span class="map-mobile-meta" id="map-mobile-meta"></span>
            <select id="map-path-select" aria-label="Highlight exploration path"></select>
          </div>
          <div class="map-mobile-actions">
            <button id="map-mobile-legend-btn" class="btn icon-btn" type="button" aria-label="Toggle map legend and gesture guide" title="Map legend">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="4" y1="7" x2="10" y2="7"/><line x1="14" y1="7" x2="20" y2="7"/><line x1="4" y1="12" x2="10" y2="12" stroke-dasharray="2 2"/><line x1="14" y1="12" x2="20" y2="12"/><line x1="4" y1="17" x2="10" y2="17" stroke-dasharray="1 2"/><line x1="14" y1="17" x2="20" y2="17"/></svg>
            </button>
          </div>
          <div class="map-toolbar-right">
            <button id="map-zoom-out" class="btn" type="button" aria-label="Zoom out">&minus;</button>
            <button id="map-zoom-fit" class="btn map-scale-btn" type="button" title="Reset zoom to fit">100%</button>
            <button id="map-zoom-in" class="btn" type="button" aria-label="Zoom in">+</button>
            <button id="map-expand-btn" class="btn map-expand-btn" type="button" aria-label="Expand map to fullscreen" title="Expand to fullscreen">
              <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="15 3 21 3 21 9"/><polyline points="9 21 3 21 3 15"/><line x1="21" y1="3" x2="14" y2="10"/><line x1="3" y1="21" x2="10" y2="14"/></svg>
              <span>Full</span>
            </button>
            <button id="map-pip-btn" class="btn" type="button" title="Switch to picture-in-picture">PiP</button>
            <button id="map-hide-btn" class="btn icon-btn" type="button" aria-label="Hide exploration map" title="Hide map">&times;</button>
          </div>
        </div>
        <div class="map-viewport" id="map-viewport">
          <div class="map-stage-transform" id="map-stage-transform">
            <svg id="exploration-svg" width="900" height="300" aria-label="Visual Exploration Map"></svg>
          </div>
          <div id="map-mobile-legend-popover" class="map-mobile-legend-popover hidden" aria-label="Mobile map legend and gestures">
            <div class="micro-label">Edge Legend</div>
            <span class="map-legend-item"><span class="map-legend-swatch solid"></span>Transition</span>
            <span class="map-legend-item"><span class="map-legend-swatch direct"></span>Direct Entry</span>
            <span class="map-legend-item"><span class="map-legend-swatch ret"></span>Return / Loop</span>
            <div class="map-mobile-legend-gestures">
              <span>Tap node to inspect &middot; Double-tap to focus</span>
              <span>Double-tap canvas to zoom &middot; Hold &amp; drag on 2nd tap</span>
            </div>
          </div>
          <div id="map-node-sheet" class="map-node-sheet sheet-hidden" aria-label="Selected Screen Inspector">
            <div class="map-sheet-head">
              <div class="map-sheet-head-main">
                <div class="micro-label" id="map-sheet-kicker">Screen</div>
                <h4 class="map-sheet-title" id="map-sheet-title"></h4>
                <div class="meta-row" id="map-sheet-meta" style="margin-top:3px;font-size:12px;"></div>
              </div>
              <button id="map-sheet-close" class="btn icon-btn map-sheet-close" type="button" aria-label="Dismiss screen card">&times;</button>
            </div>
            <div class="map-sheet-route" id="map-sheet-path-title"></div>
            <div class="map-sheet-actions">
              <button id="map-sheet-focus" class="btn" type="button">Focus</button>
              <button id="map-sheet-cycle" class="btn" type="button">Next Path</button>
              <button id="map-sheet-open" class="btn btn-ink" type="button">Open Path &rarr;</button>
            </div>
          </div>
          <div class="map-hint-float">Drag to pan &middot; Scroll or +/&minus; to zoom &middot; Click node to cycle paths</div>
          <div class="map-legend-float" aria-label="Exploration map edge legend">
            <span class="map-legend-item"><span class="map-legend-swatch solid"></span>Transition</span>
            <span class="map-legend-item"><span class="map-legend-swatch direct"></span>Direct Entry</span>
            <span class="map-legend-item"><span class="map-legend-swatch ret"></span>Return / Loop</span>
          </div>
        </div>
      </section>
    </main>

    <aside class="steps-drawer" id="steps-drawer" aria-label="Exploration Steps">
      <div class="steps-head">
        <div>
          <div class="micro-label">Navigation Flow</div>
          <h3 style="margin-top:2px;">Exploration Steps</h3>
          <div class="steps-head-meta" id="steps-panel-subtitle"></div>
        </div>
        <button id="steps-close-btn" class="btn icon-btn" type="button" aria-label="Toggle exploration steps panel" title="Hide or dock Exploration Steps">&times;</button>
      </div>
      <div class="steps-scroll steps-drawer-list" id="steps-panel-body"></div>
    </aside>
  </div>

  <nav class="mobile-dock" id="mobile-dock" aria-label="Mobile Quick Navigation">
    <div id="dock-review-controls" class="dock-review-grid">
      <button id="dock-prev" class="btn dock-btn" type="button" aria-label="Previous item">&lsaquo;</button>
      <button id="dock-picker" class="btn dock-picker" type="button" aria-label="Open navigation list">
        <span class="dock-picker-text" id="dock-picker-text">Select Path</span>
        <span aria-hidden="true">&#9652;</span>
      </button>
      <button id="dock-map" class="btn dock-btn" type="button" aria-label="Open exploration map">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="3 6 9 3 15 6 21 3 21 18 15 21 9 18 3 21"/><line x1="9" y1="3" x2="9" y2="18"/><line x1="15" y1="6" x2="15" y2="21"/></svg>
      </button>
      <button id="dock-next" class="btn dock-btn" type="button" aria-label="Next item">&rsaquo;</button>
    </div>
    <div id="dock-map-controls" class="dock-map-grid hidden">
      <button id="dock-zoom-out" class="btn dock-btn" type="button" aria-label="Zoom out">&minus;</button>
      <button id="dock-scale-fit" class="btn dock-scale-btn" type="button" aria-label="Reset map zoom to fit">100%</button>
      <button id="dock-zoom-in" class="btn dock-btn" type="button" aria-label="Zoom in">+</button>
      <button id="dock-map-back" class="btn dock-back-btn" type="button">&larr; Back to Review</button>
    </div>
  </nav>

  <div id="info-modal" class="modal-overlay hidden" role="dialog" aria-modal="true" aria-label="Session Information">
    <div class="modal-dialog">
      <div class="modal-head">
        <h3>Session Overview</h3>
        <button id="info-close-btn" class="btn icon-btn" type="button" aria-label="Close session info">&times;</button>
      </div>
      <div id="info-modal-body"></div>
    </div>
  </div>

  <div id="calibration-modal" class="modal-overlay hidden" role="dialog" aria-modal="true" aria-label="Display Physical Size Calibration">
    <div class="modal-dialog">
      <div class="modal-head">
        <div>
          <div class="micro-label">Per-Display Calibration</div>
          <h3 style="margin-top:2px;">Physical Device Sizing</h3>
        </div>
        <button id="cal-close-btn" class="btn icon-btn" type="button" aria-label="Close calibration">&times;</button>
      </div>
      <div id="cal-device-summary" class="muted"></div>
      <div class="cal-section">
        <div class="micro-label">Sizing Mode</div>
        <div class="segmented segmented-sm" role="group" aria-label="Media Sizing Mode">
          <button id="cal-mode-physical" class="seg-btn active" type="button" data-cal-mode="physical">Physical Bounded</button>
          <button id="cal-mode-fit" class="seg-btn" type="button" data-cal-mode="fit">Fit Stage Width</button>
        </div>
      </div>
      <div class="cal-section">
        <div class="micro-label">Display Density Preset</div>
        <div class="cal-presets" id="cal-presets">
          <button class="btn" type="button" data-cal-pxpin="127.2">14&Prime;/16&Prime; MBP (127 px/in)</button>
          <button class="btn" type="button" data-cal-pxpin="110.0">Default Retina (110 px/in)</button>
          <button class="btn" type="button" data-cal-pxpin="108.8">27&Prime; Studio (109 px/in)</button>
          <button class="btn" type="button" data-cal-pxpin="81.5">27&Prime; 4K @1080p (82 px/in)</button>
          <button class="btn" type="button" data-cal-pxpin="112.0">32&Prime; 6K XDR (112 px/in)</button>
        </div>
      </div>
      <div class="cal-section">
        <div style="display:flex; justify-content:space-between; font-size:12px;">
          <span>Match card ruler (85.60 mm):</span>
          <span id="cal-pxpin-readout" class="mono">110.0 px/in</span>
        </div>
        <input id="cal-pxpin-slider" class="cal-slider" type="range" min="65" max="155" step="0.5" value="110" aria-label="Calibrate CSS pixels per inch" />
        <div id="cal-card-ruler" class="cal-card-ruler">
          <span>85.60 mm card width</span>
          <span id="cal-card-px">371 px</span>
        </div>
      </div>
      <div class="cal-actions">
        <button id="cal-reset-btn" class="btn" type="button">Reset Default</button>
        <button id="cal-done-btn" class="btn" type="button">Done</button>
      </div>
    </div>
  </div>

  <div id="lightbox" class="lightbox hidden" role="dialog" aria-modal="true" aria-label="Image Lightbox">
    <div class="lightbox-header">
      <div class="lightbox-title-pill">
        <div class="lightbox-caption" id="lightbox-caption">Image Preview</div>
      </div>
      <div class="lightbox-header-actions">
        <div id="lightbox-side-switch" class="lb-seg hidden" role="group" aria-label="Before and After preview switch">
          <button id="lightbox-side-before" class="lb-seg-btn" type="button" data-lb-side="before">Before</button>
          <button id="lightbox-side-after" class="lb-seg-btn" type="button" data-lb-side="after">After</button>
        </div>
        <button id="lightbox-ann-audit-btn" class="lb-btn ann-toggle-btn active" type="button" data-toggle-ann="audit" aria-pressed="true" title="Toggle AI Audit annotations">
          <span class="ann-toggle-dot" aria-hidden="true"></span>
          <span>Audit</span>
        </button>
        <button id="lightbox-ann-diff-btn" class="lb-btn ann-toggle-btn" type="button" data-toggle-ann="diff" aria-pressed="false" title="Toggle Pixel Diff annotations">
          <span class="ann-toggle-dot-diff" aria-hidden="true"></span>
          <span>Pixel Diff</span>
        </button>
        <button id="lightbox-close" class="lb-btn lb-icon-btn" type="button" aria-label="Close preview">&times;</button>
      </div>
    </div>
    <div class="lightbox-viewport" id="lightbox-viewport">
      <div class="lightbox-transform" id="lightbox-transform">
        <div class="lightbox-stage" id="lightbox-stage">
          <img id="lightbox-img" src="" alt="Zoomed preview" draggable="false" />
          <div id="lightbox-ann-layer" class="ann-layer"></div>
        </div>
      </div>
    </div>
    <div class="lightbox-footer">
      <div class="lightbox-hud-pill">
        <button id="lightbox-zoom-out" class="lb-btn lb-icon-btn" type="button" aria-label="Zoom out">&minus;</button>
        <button id="lightbox-zoom-reset" class="lb-btn lb-scale-btn" type="button" title="Reset zoom to fit">100%</button>
        <button id="lightbox-zoom-in" class="lb-btn lb-icon-btn" type="button" aria-label="Zoom in">+</button>
        <button id="lightbox-footer-close" class="lb-btn lb-close-pill" type="button">Close</button>
      </div>
    </div>
  </div>

  <script>
  const MODEL = {payload_json};

  function esc(str) {{
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }}

  function isMobileLayout() {{
    if (window.innerWidth <= 700) return true;
    if (window.innerHeight <= 500 && window.matchMedia && window.matchMedia('(pointer: coarse)').matches) return true;
    return false;
  }}

  function isDesktop() {{
    return !isMobileLayout();
  }}

  const _allRoundsInit = Array.isArray(MODEL.rounds) ? MODEL.rounds : [];
  const _defaultRoundFilter = (MODEL.stats && Number(MODEL.stats.rounds_refined || 0) > 0) ? 'refined' : 'all';
  const _initVisibleRounds = _allRoundsInit.filter(r => _defaultRoundFilter === 'all' || r.refined);
  let _initMode = _allRoundsInit.length > 0 ? 'round' : 'exploration_path';
  let _initRoundId = _initVisibleRounds.length > 0
    ? _initVisibleRounds[0].round_id
    : (_allRoundsInit.length > 0 ? _allRoundsInit[0].round_id : null);
  try {{
    const _params = new URLSearchParams(window.location.search || '');
    const _qMode = (_params.get('mode') || '').trim().toLowerCase();
    if (_qMode === 'path' || _qMode === 'exploration_path') _initMode = 'exploration_path';
    else if (_qMode === 'issues' || _qMode === 'all_issues') _initMode = 'all_issues';
    else if (_qMode === 'round' && _allRoundsInit.length > 0) _initMode = 'round';
    const _qRound = (_params.get('round') || '').trim();
    if (_qRound && _allRoundsInit.some(r => r.round_id === _qRound)) {{
      _initRoundId = _qRound;
      _initMode = 'round';
    }}
  }} catch (_e) {{}}
  const _initRoundObj = _allRoundsInit.find(r => r.round_id === _initRoundId) || null;
  const _effectiveRoundFilter = (_initRoundObj && !_initRoundObj.refined) ? 'all' : _defaultRoundFilter;

  const state = {{
    mode: _initMode,
    roundFilter: _effectiveRoundFilter,
    selectedRoundId: _initRoundId,
    mapMode: isDesktop() ? 'pip' : 'hidden',
    selectedPathId: (_initRoundObj && _initRoundObj.primary_path_id)
      ? _initRoundObj.primary_path_id
      : ((MODEL.paths && MODEL.paths.length > 0) ? MODEL.paths[0].path_id : null),
    selectedIssueKey: null,
    compareModes: {{}},
    annStates: {{}},
    pipSize: {{ width: null, height: null }},
    theme: null,
    drawerOpen: false,
    stepsDrawerOpen: false,
    stepsOverlay: false,
    stepsDockPref: 'auto',
    displayCal: null,
    mapSelectedScreenId: null,
    mapFocusedScreenId: null,
    mapFitScale: 1,
    mapTransform: {{ scale: 1, tx: 24, ty: 24 }}
  }};
  let mapAnimRaf = 0;
  let mapInertiaRaf = 0;
  let clearPendingMapTap = () => {{}};
  let lightboxAnnScope = null;
  window.__annRegistry = {{}};

  const DEFAULT_DESKTOP_PX_PER_IN = 110.0;
  function calStorageKey() {{
    const sw = (typeof screen !== 'undefined' && screen.width) ? screen.width : 1440;
    const sh = (typeof screen !== 'undefined' && screen.height) ? screen.height : 900;
    const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) ? window.devicePixelRatio : 1;
    return `autorefine.displayCalibration.v1::${{sw}}x${{sh}}@${{dpr}}`;
  }}
  function loadDisplayCalibration() {{
    const fallback = {{ mode: 'physical', pxPerIn: DEFAULT_DESKTOP_PX_PER_IN, calibrated: false }};
    try {{
      const raw = localStorage.getItem(calStorageKey());
      if (!raw) return fallback;
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object') return fallback;
      const px = Number(parsed.pxPerIn);
      return {{
        mode: parsed.mode === 'fit' ? 'fit' : 'physical',
        pxPerIn: (px >= 50 && px <= 220) ? px : DEFAULT_DESKTOP_PX_PER_IN,
        calibrated: Boolean(parsed.calibrated),
      }};
    }} catch (_err) {{
      return fallback;
    }}
  }}
  function saveDisplayCalibration(nextCal) {{
    state.displayCal = nextCal;
    try {{
      localStorage.setItem(calStorageKey(), JSON.stringify(nextCal));
    }} catch (_err) {{}}
  }}
  state.displayCal = loadDisplayCalibration();

  function stepsIconSvg() {{
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><circle cx="4" cy="6" r="1" fill="currentColor"/><circle cx="4" cy="12" r="1" fill="currentColor"/><circle cx="4" cy="18" r="1" fill="currentColor"/></svg>';
  }}
  function rulerIconSvg() {{
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="7" width="18" height="10" rx="2"/><line x1="7" y1="7" x2="7" y2="11"/><line x1="11" y1="7" x2="11" y2="10"/><line x1="15" y1="7" x2="15" y2="11"/><line x1="19" y1="7" x2="19" y2="10"/></svg>';
  }}

  function issueKeyOf(d) {{
    return `${{d.path_id}}::${{d.defect_id}}`;
  }}

  function allDefectsFlat() {{
    const out = [];
    (MODEL.paths || []).forEach(p => {{
      (p.defects || []).forEach(d => out.push({{ ...d, path_title: p.title }}));
    }});
    return out;
  }}

  function filteredDefects() {{
    const catFilter = document.getElementById('filter-category').value;
    const stFilter = document.getElementById('filter-status').value;
    const roundSelectEl = document.getElementById('filter-round');
    const roundFilterVal = roundSelectEl ? roundSelectEl.value : 'all';
    const pathFilter = document.getElementById('filter-path').value;
    const query = document.getElementById('filter-search').value.trim().toLowerCase();
    return allDefectsFlat().filter(d => {{
      if (catFilter !== 'all' && d.category !== catFilter) return false;
      if (stFilter !== 'all' && d.status !== stFilter) return false;
      if (roundFilterVal !== 'all' && String(d.round_id || '') !== roundFilterVal) return false;
      if (pathFilter !== 'all' && d.path_id !== pathFilter) return false;
      if (query) {{
        const hay = `${{d.title}} ${{d.scene_screen}} ${{d.fix_summary}} ${{d.path_title}} ${{d.round_label || ''}}`.toLowerCase();
        if (!hay.includes(query)) return false;
      }}
      return true;
    }});
  }}

  function visibleRounds() {{
    const all = Array.isArray(MODEL.rounds) ? MODEL.rounds : [];
    if (state.roundFilter === 'refined') {{
      return all.filter(r => Boolean(r.refined));
    }}
    return all;
  }}

  function formatDurationSec(sec) {{
    const n = Number(sec);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n < 60) return `${{Math.round(n)}}s`;
    const mins = Math.floor(n / 60);
    const rem = Math.round(n % 60);
    return rem > 0 ? `${{mins}}m ${{rem}}s` : `${{mins}}m`;
  }}

  function effectiveTheme() {{
    const explicit = document.documentElement.getAttribute('data-theme');
    if (explicit === 'dark' || explicit === 'light') return explicit;
    return (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) ? 'dark' : 'light';
  }}

  function themeIconSvg(theme) {{
    if (theme === 'dark') {{
      return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
    }}
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
  }}

  function infoIconSvg() {{
    return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><line x1="12" y1="16" x2="12" y2="12"/><circle cx="12" cy="8" r="0.6" fill="currentColor"/></svg>';
  }}

  function getAnnState(scopeKey, hasAudit, hasDiff) {{
    const key = String(scopeKey || '__default__');
    if (!state.annStates[key]) {{
      state.annStates[key] = {{ audit: true, diff: !hasAudit }};
    }}
    return state.annStates[key];
  }}

  function annScopeClassNames(scopeKey, hasAudit, hasDiff) {{
    const st = getAnnState(scopeKey, hasAudit, hasDiff);
    const cls = [];
    if (!st.audit) cls.push('ann-audit-off');
    if (!st.diff) cls.push('ann-diff-off');
    return cls.join(' ');
  }}

  function renderAnnToggleControlsHtml(scopeKey, hasAudit, hasDiff) {{
    if (!hasAudit && !hasDiff) return '';
    const st = getAnnState(scopeKey, hasAudit, hasDiff);
    const scopeAttr = esc(scopeKey || '__default__');
    let btns = '';
    if (hasAudit) {{
      const act = st.audit ? 'active' : '';
      const prs = st.audit ? 'true' : 'false';
      btns += `<button class="btn ann-toggle-btn ${{act}}" type="button" data-ann-scope="${{scopeAttr}}" data-toggle-ann="audit" aria-pressed="${{prs}}" title="Toggle AI Audit annotations"><span class="ann-toggle-dot" aria-hidden="true"></span><span>Audit</span></button>`;
    }}
    if (hasDiff) {{
      const act = st.diff ? 'active' : '';
      const prs = st.diff ? 'true' : 'false';
      btns += `<button class="btn ann-toggle-btn ${{act}}" type="button" data-ann-scope="${{scopeAttr}}" data-toggle-ann="diff" aria-pressed="${{prs}}" title="Toggle Pixel Diff regions"><span class="ann-toggle-dot-diff" aria-hidden="true"></span><span>Pixel Diff</span></button>`;
    }}
    return `<span class="ann-toggle-group">${{btns}}</span>`;
  }}

  function syncAnnotationScope(scopeKey) {{
    const key = String(scopeKey || '__default__');
    const st = getAnnState(key, true, true);
    document.querySelectorAll('.compare-section[data-ann-scope]').forEach(sec => {{
      if (sec.getAttribute('data-ann-scope') !== key) return;
      sec.classList.toggle('ann-audit-off', !st.audit);
      sec.classList.toggle('ann-diff-off', !st.diff);
      sec.querySelectorAll('[data-toggle-ann="audit"]').forEach(btn => {{
        btn.classList.toggle('active', st.audit);
        btn.setAttribute('aria-pressed', st.audit ? 'true' : 'false');
      }});
      sec.querySelectorAll('[data-toggle-ann="diff"]').forEach(btn => {{
        btn.classList.toggle('active', st.diff);
        btn.setAttribute('aria-pressed', st.diff ? 'true' : 'false');
      }});
    }});
    if (lightboxAnnScope === key && lightbox) {{
      lightbox.classList.toggle('ann-audit-off', !st.audit);
      lightbox.classList.toggle('ann-diff-off', !st.diff);
      if (lightboxAnnAuditBtn) {{
        lightboxAnnAuditBtn.classList.toggle('active', st.audit);
        lightboxAnnAuditBtn.setAttribute('aria-pressed', st.audit ? 'true' : 'false');
      }}
      if (lightboxAnnDiffBtn) {{
        lightboxAnnDiffBtn.classList.toggle('active', st.diff);
        lightboxAnnDiffBtn.setAttribute('aria-pressed', st.diff ? 'true' : 'false');
      }}
    }}
  }}

  function toggleAnnotationSource(scopeKey, source) {{
    const key = String(scopeKey || '__default__');
    const st = getAnnState(key, true, true);
    if (source === 'diff') st.diff = !st.diff;
    else st.audit = !st.audit;
    syncAnnotationScope(key);
  }}

  function clampPipSize(width, height) {{
    const minW = 280;
    const minH = 180;
    const maxW = Math.max(minW, Math.floor(window.innerWidth * 0.5));
    const maxH = Math.max(minH, Math.min(Math.floor(window.innerHeight * 0.78), window.innerHeight - 48));
    return {{
      width: Math.max(minW, Math.min(maxW, Math.round(width))),
      height: Math.max(minH, Math.min(maxH, Math.round(height)))
    }};
  }}

  function applyPipSize() {{
    const mapView = document.getElementById('map-view');
    const appShell = document.querySelector('.app-shell');
    if (!mapView || !appShell) return;
    if (state.mapMode !== 'pip' || !isDesktop()) {{
      mapView.style.width = '';
      mapView.style.height = '';
      mapView.classList.remove('pip-wide');
      appShell.style.removeProperty('--pip-clearance');
      return;
    }}
    if (state.pipSize.width && state.pipSize.height) {{
      const clamped = clampPipSize(state.pipSize.width, state.pipSize.height);
      state.pipSize = clamped;
      mapView.style.width = clamped.width + 'px';
      mapView.style.height = clamped.height + 'px';
      mapView.classList.toggle('pip-wide', clamped.width >= 460);
      appShell.style.setProperty('--pip-clearance', (clamped.height + 48) + 'px');
    }} else {{
      mapView.style.width = '';
      mapView.style.height = '';
      mapView.classList.remove('pip-wide');
      appShell.style.removeProperty('--pip-clearance');
    }}
  }}

  function syncThemeIcons() {{
    const icon = themeIconSvg(effectiveTheme());
    ['theme-toggle', 'mobile-theme-toggle'].forEach(id => {{
      const el = document.getElementById(id);
      if (el) el.innerHTML = icon;
    }});
  }}

  function toggleTheme() {{
    const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    state.theme = next;
    try {{ localStorage.setItem('auto-refine-theme', next); }} catch (_e) {{}}
    syncThemeIcons();
  }}

  function pushOverlayHistory() {{
    if (typeof history !== 'undefined' && history.pushState) {{
      const cur = history.state;
      if (!cur || !cur.autoRefineOverlay) {{
        try {{ history.pushState({{ autoRefineOverlay: true }}, ''); }} catch (_err) {{}}
      }}
    }}
  }}
  function popOverlayHistoryIfNeeded() {{
    if (typeof history !== 'undefined' && history.replaceState) {{
      const cur = history.state;
      if (cur && cur.autoRefineOverlay) {{
        try {{ history.replaceState(null, ''); }} catch (_err) {{}}
      }}
    }}
  }}

  const infoModal = document.getElementById('info-modal');
  function openInfoModal(opts = {{}}) {{
    const s = MODEL.stats;
    const pct = s.paths_total > 0 ? Math.round((s.paths_passed / s.paths_total) * 100) : 0;
    const sources = (MODEL.discovery_sources || []).join(', ');
    document.getElementById('info-modal-body').innerHTML = `
      <div>
        <div class="micro-label">${{esc(MODEL.platform || 'Multi-Platform')}}</div>
        <div style="font-size:17px; font-weight:650; margin-top:2px;">${{esc(MODEL.app_name || 'Auto Refine')}}</div>
      </div>
      <div class="info-grid">
        <div>
          <div class="micro-label">Path Coverage</div>
          <div class="info-val">${{s.paths_passed}} / ${{s.paths_total}} (${{pct}}%)</div>
        </div>
        <div>
          <div class="micro-label">Mapped Screens</div>
          <div class="info-val">${{s.screens_total}}</div>
        </div>
        <div>
          <div class="micro-label">Fixed Issues</div>
          <div class="info-val">${{s.defects_fixed}} / ${{s.defects_total}}</div>
          <div class="muted">${{s.defects_static}} static &middot; ${{s.defects_motion}} motion</div>
        </div>
        <div>
          <div class="micro-label">Refinement Rounds</div>
          <div class="info-val">${{s.rounds_total || 0}}</div>
          <div class="muted">${{s.rounds_refined || 0}} refined</div>
        </div>
        <div>
          <div class="micro-label">Offline Media</div>
          <div class="info-val">${{s.packaged_media_files}} files</div>
        </div>
      </div>
      <div class="info-meta">
        <div><strong>Session:</strong> <span class="mono">${{esc(MODEL.session_id)}}</span></div>
        <div><strong>Discovered from:</strong> <span class="mono">${{esc(sources || 'accessibility_tree')}}</span></div>
        <div><strong>Generated:</strong> <span class="mono">${{esc(MODEL.generated_at)}}</span></div>
      </div>
    `;
    if (infoModal.classList.contains('hidden')) {{
      infoModal.classList.remove('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }}
  }}
  function closeInfoModal(opts = {{}}) {{
    if (!infoModal.classList.contains('hidden')) {{
      infoModal.classList.add('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }}
  }}
  document.getElementById('info-close-btn').addEventListener('click', () => closeInfoModal());
  infoModal.addEventListener('click', (e) => {{ if (e.target === infoModal) closeInfoModal(); }});

  const lightbox = document.getElementById('lightbox');
  const lightboxCaption = document.getElementById('lightbox-caption');
  const lightboxSideSwitch = document.getElementById('lightbox-side-switch');
  const lightboxSideBeforeBtn = document.getElementById('lightbox-side-before');
  const lightboxSideAfterBtn = document.getElementById('lightbox-side-after');
  const lightboxViewport = document.getElementById('lightbox-viewport');
  const lightboxTransform = document.getElementById('lightbox-transform');
  const lightboxStage = document.getElementById('lightbox-stage');
  const lightboxImg = document.getElementById('lightbox-img');
  const lightboxAnnLayer = document.getElementById('lightbox-ann-layer');
  const lightboxClose = document.getElementById('lightbox-close');
  const lightboxFooterClose = document.getElementById('lightbox-footer-close');
  const lightboxAnnAuditBtn = document.getElementById('lightbox-ann-audit-btn');
  const lightboxAnnDiffBtn = document.getElementById('lightbox-ann-diff-btn');
  const lightboxZoomIn = document.getElementById('lightbox-zoom-in');
  const lightboxZoomOut = document.getElementById('lightbox-zoom-out');
  const lightboxZoomReset = document.getElementById('lightbox-zoom-reset');

  const lightboxState = {{ scale: 1, tx: 0, ty: 0, baseW: 0, baseH: 0 }};
  const lightboxContext = {{ sourceEl: null, pair: null, annotations: [], side: 'both', scopeKey: null, hintW: 0, hintH: 0, animTimer: null }};
  const prefersReducedMotion = () => Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  function clearLightboxAnimTransition() {{
    if (lightboxContext.animTimer) {{
      clearTimeout(lightboxContext.animTimer);
      lightboxContext.animTimer = null;
    }}
    if (lightboxTransform) lightboxTransform.style.transition = '';
  }}

  function clampLightboxTransform() {{
    if (!lightboxViewport) return;
    const vw = lightboxViewport.clientWidth || window.innerWidth;
    const vh = lightboxViewport.clientHeight || window.innerHeight;
    const s = Math.max(1.0, Math.min(6.0, lightboxState.scale));
    lightboxState.scale = s;
    const scaledW = lightboxState.baseW * s;
    const scaledH = lightboxState.baseH * s;
    if (scaledW <= vw) {{
      lightboxState.tx = (vw - scaledW) / 2;
    }} else {{
      const minX = vw - scaledW - 24;
      const maxX = 24;
      lightboxState.tx = Math.max(minX, Math.min(maxX, lightboxState.tx));
    }}
    if (scaledH <= vh) {{
      lightboxState.ty = (vh - scaledH) / 2;
    }} else {{
      const minY = vh - scaledH - 24;
      const maxY = 24;
      lightboxState.ty = Math.max(minY, Math.min(maxY, lightboxState.ty));
    }}
  }}

  function applyLightboxTransform() {{
    clampLightboxTransform();
    if (lightboxTransform) {{
      lightboxTransform.style.transform = `translate(${{lightboxState.tx}}px, ${{lightboxState.ty}}px) scale(${{lightboxState.scale}})`;
    }}
    if (lightboxZoomReset) {{
      lightboxZoomReset.textContent = Math.round(lightboxState.scale * 100) + '%';
    }}
  }}

  function fitLightboxImage(hintW = 0, hintH = 0) {{
    if (!lightboxViewport || !lightboxStage || !lightboxImg) return;
    const vw = lightboxViewport.clientWidth || window.innerWidth;
    const vh = lightboxViewport.clientHeight || window.innerHeight;
    const pad = isDesktop() ? 32 : 16;
    const natW = lightboxImg.naturalWidth || hintW || lightboxContext.hintW || 800;
    const natH = lightboxImg.naturalHeight || hintH || lightboxContext.hintH || 600;
    const availW = Math.max(120, vw - pad * 2);
    const availH = Math.max(120, vh - pad * 2);
    const fitRatio = Math.min(availW / natW, availH / natH);
    const baseW = Math.max(60, Math.round(natW * fitRatio));
    const baseH = Math.max(60, Math.round(natH * fitRatio));
    lightboxStage.style.width = baseW + 'px';
    lightboxStage.style.height = baseH + 'px';
    lightboxState.baseW = baseW;
    lightboxState.baseH = baseH;
    lightboxState.scale = 1;
    lightboxState.tx = (vw - baseW) / 2;
    lightboxState.ty = (vh - baseH) / 2;
    applyLightboxTransform();
  }}

  function zoomLightboxBy(factor, anchorX, anchorY) {{
    if (!lightboxViewport) return;
    clearLightboxAnimTransition();
    const vw = lightboxViewport.clientWidth || window.innerWidth;
    const vh = lightboxViewport.clientHeight || window.innerHeight;
    const cx = typeof anchorX === 'number' ? anchorX : vw / 2;
    const cy = typeof anchorY === 'number' ? anchorY : vh / 2;
    const oldScale = lightboxState.scale;
    const nextScale = Math.max(1.0, Math.min(6.0, oldScale * factor));
    const ratio = nextScale / oldScale;
    lightboxState.scale = nextScale;
    lightboxState.tx = cx - (cx - lightboxState.tx) * ratio;
    lightboxState.ty = cy - (cy - lightboxState.ty) * ratio;
    applyLightboxTransform();
  }}

  function wireLightboxViewport() {{
    if (!lightbox || !lightboxViewport) return;
    const lbPointers = new Map();
    const g = {{ mode: 'none', startX: 0, startY: 0, origTx: 0, origTy: 0, startDist: 1, startScale: 1, startMidX: 0, startMidY: 0, movedDist: 0 }};
    let lastTapTime = 0;
    let lastTapX = 0;
    let lastTapY = 0;

    const getTwo = () => Array.from(lbPointers.values()).slice(0, 2);
    const beginPinch = () => {{
      const [p1, p2] = getTwo();
      const rect = lightboxViewport.getBoundingClientRect();
      g.mode = 'pinch';
      g.startDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
      g.startScale = lightboxState.scale;
      g.origTx = lightboxState.tx;
      g.origTy = lightboxState.ty;
      g.startMidX = (p1.x + p2.x) / 2 - rect.left;
      g.startMidY = (p1.y + p2.y) / 2 - rect.top;
      g.movedDist = 12;
    }};
    const beginPan = (pt) => {{
      g.mode = 'pan';
      g.startX = pt.x;
      g.startY = pt.y;
      g.origTx = lightboxState.tx;
      g.origTy = lightboxState.ty;
    }};

    lightboxViewport.addEventListener('pointerdown', (e) => {{
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      clearLightboxAnimTransition();
      lbPointers.set(e.pointerId, {{ x: e.clientX, y: e.clientY }});
      try {{ lightboxViewport.setPointerCapture(e.pointerId); }} catch (_err) {{}}
      lightboxViewport.classList.add('dragging');
      if (lbPointers.size === 1) {{
        g.movedDist = 0;
        beginPan({{ x: e.clientX, y: e.clientY }});
      }} else if (lbPointers.size >= 2) {{
        beginPinch();
      }}
    }});

    lightboxViewport.addEventListener('pointermove', (e) => {{
      if (!lbPointers.has(e.pointerId)) return;
      lbPointers.set(e.pointerId, {{ x: e.clientX, y: e.clientY }});
      if (lbPointers.size >= 2) {{
        if (g.mode !== 'pinch') beginPinch();
        const [p1, p2] = getTwo();
        const rect = lightboxViewport.getBoundingClientRect();
        const curDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
        const curMidX = (p1.x + p2.x) / 2 - rect.left;
        const curMidY = (p1.y + p2.y) / 2 - rect.top;
        const nextScale = Math.max(1.0, Math.min(6.0, g.startScale * (curDist / g.startDist)));
        const ratio = nextScale / g.startScale;
        lightboxState.scale = nextScale;
        lightboxState.tx = curMidX - (g.startMidX - g.origTx) * ratio;
        lightboxState.ty = curMidY - (g.startMidY - g.origTy) * ratio;
        g.movedDist = Math.max(g.movedDist, 12);
        applyLightboxTransform();
      }} else if (lbPointers.size === 1 && g.mode === 'pan') {{
        const dx = e.clientX - g.startX;
        const dy = e.clientY - g.startY;
        g.movedDist = Math.max(g.movedDist, Math.hypot(dx, dy));
        if (lightboxState.scale > 1.01) {{
          lightboxState.tx = g.origTx + dx;
          lightboxState.ty = g.origTy + dy;
          applyLightboxTransform();
        }}
      }}
    }});

    const endLbPtr = (e) => {{
      if (!lbPointers.has(e.pointerId)) return;
      lbPointers.delete(e.pointerId);
      try {{ lightboxViewport.releasePointerCapture(e.pointerId); }} catch (_err) {{}}
      if (lbPointers.size >= 2) {{
        beginPinch();
      }} else if (lbPointers.size === 1) {{
        beginPan(Array.from(lbPointers.values())[0]);
      }} else {{
        const wasTap = g.mode === 'pan' && g.movedDist < 8;
        g.mode = 'none';
        lightboxViewport.classList.remove('dragging');
        if (wasTap) {{
          const now = Date.now();
          const rect = lightboxViewport.getBoundingClientRect();
          const tapX = e.clientX - rect.left;
          const tapY = e.clientY - rect.top;
          if (now - lastTapTime < 300 && Math.hypot(tapX - lastTapX, tapY - lastTapY) < 32) {{
            lastTapTime = 0;
            if (lightboxState.scale > 1.05) fitLightboxImage();
            else zoomLightboxBy(2.5, tapX, tapY);
          }} else {{
            lastTapTime = now;
            lastTapX = tapX;
            lastTapY = tapY;
            if (e.target === lightboxViewport && lightboxState.scale <= 1.02) {{
              closeZoom();
            }}
          }}
        }}
      }}
    }};
    lightboxViewport.addEventListener('pointerup', endLbPtr);
    lightboxViewport.addEventListener('pointercancel', endLbPtr);
    lightboxViewport.addEventListener('touchmove', (e) => {{
      if (!lightbox.classList.contains('hidden')) e.preventDefault();
    }}, {{ passive: false }});
    ['gesturestart', 'gesturechange', 'gestureend'].forEach(evtName => {{
      lightbox.addEventListener(evtName, (e) => e.preventDefault(), {{ passive: false }});
    }});
    lightboxViewport.addEventListener('wheel', (e) => {{
      e.preventDefault();
      const rect = lightboxViewport.getBoundingClientRect();
      const factor = e.deltaY < 0 ? 1.15 : 0.87;
      zoomLightboxBy(factor, e.clientX - rect.left, e.clientY - rect.top);
    }}, {{ passive: false }});
  }}

  function closeZoom(opts = {{}}) {{
    if (!lightbox.classList.contains('hidden')) {{
      clearLightboxAnimTransition();
      const srcEl = lightboxContext.sourceEl;
      if (srcEl && srcEl.isConnected && lightboxTransform && lightboxViewport && lightboxState.baseW > 0 && !prefersReducedMotion()) {{
        const srcRect = srcEl.getBoundingClientRect();
        const vpRect = lightboxViewport.getBoundingClientRect();
        if (srcRect.width >= 16 && srcRect.height >= 16 && srcRect.bottom > 0 && srcRect.top < window.innerHeight) {{
          const endScale = Math.max(0.08, Math.min(srcRect.width / lightboxState.baseW, srcRect.height / lightboxState.baseH));
          const endTx = (srcRect.left - vpRect.left) + (srcRect.width - lightboxState.baseW * endScale) / 2;
          const endTy = (srcRect.top - vpRect.top) + (srcRect.height - lightboxState.baseH * endScale) / 2;
          lightboxTransform.style.transition = 'transform 200ms cubic-bezier(0.32, 0, 0.67, 0)';
          lightboxTransform.style.transform = `translate(${{endTx}}px, ${{endTy}}px) scale(${{endScale}})`;
        }}
      }}
      lightbox.classList.add('hidden');
      document.body.classList.remove('lightbox-open');
      lightboxContext.animTimer = setTimeout(() => {{
        clearLightboxAnimTransition();
        if (lightbox.classList.contains('hidden') && lightboxAnnLayer) {{
          lightboxAnnLayer.innerHTML = '';
        }}
      }}, 220);
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }}
  }}
  function syncLightboxSideSwitch() {{
    const hasPair = Boolean(lightboxContext.pair && lightboxContext.pair.beforeSrc && lightboxContext.pair.afterSrc);
    if (lightboxSideSwitch) lightboxSideSwitch.classList.toggle('hidden', !hasPair);
    if (lightboxSideBeforeBtn) lightboxSideBeforeBtn.classList.toggle('active', lightboxContext.side === 'before');
    if (lightboxSideAfterBtn) lightboxSideAfterBtn.classList.toggle('active', lightboxContext.side === 'after');
  }}
  function switchLightboxSide(targetSide) {{
    const pair = lightboxContext.pair;
    if (!pair || !pair.beforeSrc || !pair.afterSrc) return;
    const nextSide = targetSide === 'before' ? 'before' : 'after';
    if (nextSide === lightboxContext.side) return;
    const nextSrc = nextSide === 'before' ? pair.beforeSrc : pair.afterSrc;
    const nextCap = nextSide === 'before' ? (pair.beforeLabel || 'Before') : (pair.afterLabel || 'After');
    lightboxContext.side = nextSide;
    if (lightboxCaption) lightboxCaption.textContent = nextCap;
    if (lightboxAnnLayer) {{
      lightboxAnnLayer.innerHTML = renderAnnotationBoxesHtml(lightboxContext.annotations, nextSide, {{ isAfterVariant: nextSide === 'after' }});
    }}
    syncLightboxSideSwitch();
    if (lightboxImg) lightboxImg.src = nextSrc;
  }}
  if (lightboxSideBeforeBtn) lightboxSideBeforeBtn.addEventListener('click', (e) => {{ e.stopPropagation(); switchLightboxSide('before'); }});
  if (lightboxSideAfterBtn) lightboxSideAfterBtn.addEventListener('click', (e) => {{ e.stopPropagation(); switchLightboxSide('after'); }});
  if (lightboxClose) {{
    lightboxClose.addEventListener('click', (e) => {{
      e.stopPropagation();
      closeZoom();
    }});
  }}
  if (lightboxFooterClose) {{
    lightboxFooterClose.addEventListener('click', (e) => {{
      e.stopPropagation();
      closeZoom();
    }});
  }}
  if (lightboxZoomIn) lightboxZoomIn.addEventListener('click', () => zoomLightboxBy(1.35));
  if (lightboxZoomOut) lightboxZoomOut.addEventListener('click', () => zoomLightboxBy(1 / 1.35));
  if (lightboxZoomReset) lightboxZoomReset.addEventListener('click', () => {{
    clearLightboxAnimTransition();
    fitLightboxImage();
  }});
  if (lightboxAnnAuditBtn) {{
    lightboxAnnAuditBtn.addEventListener('click', (e) => {{
      e.stopPropagation();
      toggleAnnotationSource(lightboxAnnScope || '__lightbox__', 'audit');
    }});
  }}
  if (lightboxAnnDiffBtn) {{
    lightboxAnnDiffBtn.addEventListener('click', (e) => {{
      e.stopPropagation();
      toggleAnnotationSource(lightboxAnnScope || '__lightbox__', 'diff');
    }});
  }}
  if (lightboxImg) {{
    lightboxImg.addEventListener('load', () => {{
      if (!lightbox.classList.contains('hidden')) {{
        if (lightboxState.scale <= 1.01) fitLightboxImage();
      }}
    }});
  }}
  function openZoom(src, annotations, side, caption, scopeKey, opts = {{}}) {{
    if (!src) return;
    clearLightboxAnimTransition();
    const list = Array.isArray(annotations) ? annotations : [];
    const targetSide = side || 'both';
    const hasAudit = list.some(a => (a.source || 'audit') === 'audit');
    const hasDiff = list.some(a => a.source === 'diff');
    const sourceEl = opts && opts.sourceEl ? opts.sourceEl : null;
    const pair = (opts && opts.pair && opts.pair.beforeSrc && opts.pair.afterSrc) ? opts.pair : null;
    let hintW = 0;
    let hintH = 0;
    if (sourceEl) {{
      const refImg = sourceEl.tagName === 'IMG'
        ? sourceEl
        : (sourceEl.querySelector(`img[src="${{src}}"]`) || sourceEl.querySelector('img'));
      if (refImg && refImg.naturalWidth > 0) {{
        hintW = refImg.naturalWidth;
        hintH = refImg.naturalHeight;
      }}
    }}
    lightboxAnnScope = scopeKey || '__lightbox__';
    lightboxContext.sourceEl = sourceEl;
    lightboxContext.pair = pair;
    lightboxContext.annotations = list;
    lightboxContext.side = targetSide;
    lightboxContext.scopeKey = lightboxAnnScope;
    lightboxContext.hintW = hintW;
    lightboxContext.hintH = hintH;
    getAnnState(lightboxAnnScope, hasAudit, hasDiff);
    if (lightboxCaption) lightboxCaption.textContent = caption || 'Image Preview';
    if (lightboxAnnLayer) {{
      lightboxAnnLayer.innerHTML = renderAnnotationBoxesHtml(list, targetSide, {{ isAfterVariant: targetSide === 'after' }});
    }}
    if (lightboxAnnAuditBtn) {{
      lightboxAnnAuditBtn.classList.toggle('hidden', !hasAudit);
    }}
    if (lightboxAnnDiffBtn) {{
      lightboxAnnDiffBtn.classList.toggle('hidden', !hasDiff);
    }}
    syncLightboxSideSwitch();
    syncAnnotationScope(lightboxAnnScope);
    lightboxImg.src = src;
    if (lightbox.classList.contains('hidden')) {{
      lightbox.classList.remove('hidden');
      document.body.classList.add('lightbox-open');
      if (!isDesktop()) pushOverlayHistory();
    }}
    fitLightboxImage(hintW, hintH);
    const srcRect = (sourceEl && sourceEl.getBoundingClientRect) ? sourceEl.getBoundingClientRect() : null;
    if (srcRect && srcRect.width >= 16 && srcRect.height >= 16 && lightboxViewport && lightboxTransform && !prefersReducedMotion()) {{
      const vpRect = lightboxViewport.getBoundingClientRect();
      const startScale = Math.max(0.08, Math.min(srcRect.width / lightboxState.baseW, srcRect.height / lightboxState.baseH));
      const startTx = (srcRect.left - vpRect.left) + (srcRect.width - lightboxState.baseW * startScale) / 2;
      const startTy = (srcRect.top - vpRect.top) + (srcRect.height - lightboxState.baseH * startScale) / 2;
      lightboxTransform.style.transition = 'none';
      lightboxTransform.style.transform = `translate(${{startTx}}px, ${{startTy}}px) scale(${{startScale}})`;
      void lightboxTransform.offsetWidth;
      lightboxTransform.style.transition = 'transform 280ms cubic-bezier(0.2, 0.9, 0.2, 1)';
      applyLightboxTransform();
      lightboxContext.animTimer = setTimeout(() => {{
        clearLightboxAnimTransition();
      }}, 300);
    }} else {{
      requestAnimationFrame(() => fitLightboxImage(hintW, hintH));
    }}
  }}

  let lockedScrollY = 0;
  function syncOverlayScrollLock() {{
    const calVisible = Boolean(typeof calModal !== 'undefined' && calModal && !calModal.classList.contains('hidden'));
    const infoVisible = Boolean(infoModal && !infoModal.classList.contains('hidden'));
    const mobileSheetOpen = isMobileLayout() && (state.drawerOpen || state.stepsDrawerOpen || calVisible || infoVisible);
    const desktopOverlayOpen = !isMobileLayout() && ((state.stepsOverlay && state.stepsDrawerOpen) || calVisible || infoVisible);
    const appShell = document.querySelector('.app-shell');
    if (appShell) appShell.classList.toggle('overlay-pane-lock', desktopOverlayOpen);
    const wasLocked = document.body.classList.contains('drawer-scroll-lock');
    if (mobileSheetOpen && !wasLocked) {{
      lockedScrollY = window.scrollY || window.pageYOffset || 0;
      document.body.style.top = `-${{lockedScrollY}}px`;
      document.body.classList.add('drawer-scroll-lock');
    }} else if (!mobileSheetOpen && wasLocked) {{
      document.body.classList.remove('drawer-scroll-lock');
      document.body.style.top = '';
      window.scrollTo(0, lockedScrollY);
    }}
  }}
  function wireOverlayScrollContainment() {{
    const backdrop = document.getElementById('drawer-backdrop');
    if (backdrop) {{
      ['touchmove', 'wheel'].forEach(evtName => {{
        backdrop.addEventListener(evtName, (e) => {{
          if (!backdrop.classList.contains('hidden')) e.preventDefault();
        }}, {{ passive: false }});
      }});
    }}
    const guardDrawerScroll = (drawerId, scrollerSelector) => {{
      const drawerEl = document.getElementById(drawerId);
      if (!drawerEl) return;
      let touchStartY = 0;
      drawerEl.addEventListener('touchstart', (e) => {{
        if (e.touches && e.touches.length > 0) touchStartY = e.touches[0].clientY;
      }}, {{ passive: true }});
      drawerEl.addEventListener('touchmove', (e) => {{
        if (!drawerEl.classList.contains('open')) return;
        if (!isMobileLayout() && !state.stepsOverlay) return;
        const scroller = e.target && e.target.closest ? e.target.closest(scrollerSelector) : null;
        if (!scroller || scroller.scrollHeight <= scroller.clientHeight + 1) {{
          e.preventDefault();
          return;
        }}
        if (e.touches && e.touches.length > 0) {{
          const dy = e.touches[0].clientY - touchStartY;
          const atTop = scroller.scrollTop <= 0 && dy > 0;
          const atBottom = (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1) && dy < 0;
          if (atTop || atBottom) e.preventDefault();
        }}
      }}, {{ passive: false }});
      drawerEl.addEventListener('wheel', (e) => {{
        if (!drawerEl.classList.contains('open')) return;
        if (!isMobileLayout() && !state.stepsOverlay) return;
        const scroller = e.target && e.target.closest ? e.target.closest(scrollerSelector) : null;
        if (!scroller || scroller.scrollHeight <= scroller.clientHeight + 1) {{
          e.preventDefault();
          return;
        }}
        const atTop = scroller.scrollTop <= 0 && e.deltaY < 0;
        const atBottom = (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 1) && e.deltaY > 0;
        if (atTop || atBottom) e.preventDefault();
      }}, {{ passive: false }});
    }};
    guardDrawerScroll('steps-drawer', '#steps-panel-body, .steps-drawer-list, .steps-scroll');
    guardDrawerScroll('nav-drawer', '.sidebar-scroll');
  }}

  function syncBackdrop() {{
    const anyOpen = state.drawerOpen || (state.stepsDrawerOpen && (state.stepsOverlay || isMobileLayout()));
    document.getElementById('drawer-backdrop').classList.toggle('hidden', !anyOpen);
    syncOverlayScrollLock();
  }}
  function openDrawer(opts = {{}}) {{
    if (state.stepsDrawerOpen) closeStepsDrawer({{ fromPopstate: true }});
    if (!state.drawerOpen) {{
      state.drawerOpen = true;
      document.getElementById('nav-drawer').classList.add('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }}
  }}
  function closeDrawer(opts = {{}}) {{
    if (state.drawerOpen) {{
      state.drawerOpen = false;
      document.getElementById('nav-drawer').classList.remove('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }}
  }}
  function openStepsDrawer(opts = {{}}) {{
    if (state.drawerOpen) closeDrawer({{ fromPopstate: true }});
    if (!state.stepsDrawerOpen) {{
      state.stepsDrawerOpen = true;
      document.getElementById('steps-drawer').classList.add('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }}
  }}
  function closeStepsDrawer(opts = {{}}) {{
    if (state.stepsDrawerOpen) {{
      state.stepsDrawerOpen = false;
      document.getElementById('steps-drawer').classList.remove('open');
      syncBackdrop();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }}
  }}
  function updateStepsControlsUi() {{
    const topBtn = document.getElementById('top-steps-btn');
    const closeBtn = document.getElementById('steps-close-btn');
    if (topBtn) {{
      const p = activeStepsContext().path;
      const cnt = (p && p.steps) ? p.steps.length : 0;
      if (state.stepsOverlay) topBtn.textContent = cnt > 0 ? `Steps (${{cnt}})` : 'Steps';
      else topBtn.textContent = 'Hide Steps';
    }}
    if (closeBtn) {{
      closeBtn.innerHTML = state.stepsOverlay ? '&times;' : '&rsaquo;';
      closeBtn.title = state.stepsOverlay ? 'Close Exploration Steps' : 'Collapse Exploration Steps panel';
    }}
  }}
  function syncResponsiveStepsLayout() {{
    const appShell = document.querySelector('.app-shell');
    if (!appShell) return;
    if (isMobileLayout()) {{
      state.stepsOverlay = true;
      appShell.classList.add('steps-overlay-mode');
      updateStepsControlsUi();
      syncBackdrop();
      return;
    }}
    const dd = MODEL.device_display || {{}};
    const ff = String(dd.form_factor || '').toLowerCase();
    const wideMedia = (ff === 'tablet' || ff === 'desktop');
    const autoThresh = wideMedia ? 1440 : 1280;
    let shouldOverlay = false;
    if (state.stepsDockPref === 'collapsed') shouldOverlay = true;
    else if (state.stepsDockPref === 'docked') shouldOverlay = window.innerWidth < 1020;
    else shouldOverlay = window.innerWidth < autoThresh;

    state.stepsOverlay = shouldOverlay;
    appShell.classList.toggle('steps-overlay-mode', shouldOverlay);
    if (!shouldOverlay && state.stepsDrawerOpen) {{
      state.stepsDrawerOpen = false;
      document.getElementById('steps-drawer').classList.remove('open');
    }}
    updateStepsControlsUi();
    syncBackdrop();
  }}
  function toggleDesktopSteps() {{
    const dd = MODEL.device_display || {{}};
    const ff = String(dd.form_factor || '').toLowerCase();
    const autoThresh = (ff === 'tablet' || ff === 'desktop') ? 1440 : 1280;
    if (state.stepsOverlay) {{
      if (!isMobileLayout() && window.innerWidth >= autoThresh && state.stepsDockPref === 'collapsed') {{
        state.stepsDockPref = 'auto';
        closeStepsDrawer({{ fromPopstate: true }});
        syncResponsiveStepsLayout();
        applyPhysicalMediaBounds();
        return;
      }}
      if (state.stepsDrawerOpen) closeStepsDrawer();
      else openStepsDrawer();
      return;
    }}
    state.stepsDockPref = 'collapsed';
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
  }}
  document.getElementById('drawer-backdrop').addEventListener('click', () => {{
    closeDrawer();
    closeStepsDrawer();
  }});
  document.getElementById('sheet-close-btn').addEventListener('click', () => closeDrawer());
  document.getElementById('steps-close-btn').addEventListener('click', () => {{
    if (state.stepsOverlay) {{
      closeStepsDrawer();
    }} else {{
      state.stepsDockPref = 'collapsed';
      syncResponsiveStepsLayout();
      applyPhysicalMediaBounds();
    }}
  }});

  const calModal = document.getElementById('calibration-modal');
  function syncCalibrationModalUi() {{
    const cal = state.displayCal || loadDisplayCalibration();
    const dd = MODEL.device_display || {{}};
    const sumEl = document.getElementById('cal-device-summary');
    if (sumEl) {{
      if (dd.physical_width_mm && dd.physical_height_mm) {{
        sumEl.textContent = `Target: ${{dd.device_name || 'Captured Device'}} (${{dd.physical_width_mm}} × ${{dd.physical_height_mm}} mm @ ${{dd.ppi || 0}} PPI). Bounded automatically to remaining stage space.`;
      }} else {{
        sumEl.textContent = 'Calibrate your viewer monitor density so screenshots match physical dimensions when stage space allows.';
      }}
    }}
    document.querySelectorAll('[data-cal-mode]').forEach(btn => {{
      btn.classList.toggle('active', btn.getAttribute('data-cal-mode') === cal.mode);
    }});
    const slider = document.getElementById('cal-pxpin-slider');
    if (slider) slider.value = String(cal.pxPerIn);
    const readout = document.getElementById('cal-pxpin-readout');
    if (readout) readout.textContent = `${{Number(cal.pxPerIn).toFixed(1)}} px/in${{cal.calibrated ? ' (saved)' : ' (default)'}}`;
    const cardPx = Math.round((85.6 / 25.4) * Number(cal.pxPerIn));
    const cardRuler = document.getElementById('cal-card-ruler');
    const cardPxEl = document.getElementById('cal-card-px');
    if (cardRuler) cardRuler.style.width = `${{cardPx}}px`;
    if (cardPxEl) cardPxEl.textContent = `${{cardPx}} px`;
    document.querySelectorAll('#cal-presets [data-cal-pxpin]').forEach(btn => {{
      const v = parseFloat(btn.getAttribute('data-cal-pxpin') || '0');
      btn.classList.toggle('active', Math.abs(v - Number(cal.pxPerIn)) < 0.6);
    }});
  }}
  function openCalibrationModal(opts = {{}}) {{
    syncCalibrationModalUi();
    if (calModal.classList.contains('hidden')) {{
      calModal.classList.remove('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) pushOverlayHistory();
    }}
  }}
  function closeCalibrationModal(opts = {{}}) {{
    if (!calModal.classList.contains('hidden')) {{
      calModal.classList.add('hidden');
      syncOverlayScrollLock();
      if (!opts.fromPopstate && !isDesktop()) popOverlayHistoryIfNeeded();
    }}
  }}
  document.getElementById('cal-close-btn').addEventListener('click', () => closeCalibrationModal());
  document.getElementById('cal-done-btn').addEventListener('click', () => closeCalibrationModal());
  calModal.addEventListener('click', (e) => {{ if (e.target === calModal) closeCalibrationModal(); }});
  document.querySelectorAll('[data-cal-mode]').forEach(btn => {{
    btn.addEventListener('click', () => {{
      const cal = state.displayCal || loadDisplayCalibration();
      saveDisplayCalibration({{ ...cal, mode: btn.getAttribute('data-cal-mode') === 'fit' ? 'fit' : 'physical' }});
      syncCalibrationModalUi();
      applyPhysicalMediaBounds();
    }});
  }});
  document.querySelectorAll('#cal-presets [data-cal-pxpin]').forEach(btn => {{
    btn.addEventListener('click', () => {{
      const px = parseFloat(btn.getAttribute('data-cal-pxpin') || '110');
      saveDisplayCalibration({{ mode: 'physical', pxPerIn: px, calibrated: true }});
      syncCalibrationModalUi();
      applyPhysicalMediaBounds();
    }});
  }});
  document.getElementById('cal-pxpin-slider').addEventListener('input', (e) => {{
    const px = parseFloat(e.target.value || '110');
    saveDisplayCalibration({{ mode: 'physical', pxPerIn: px, calibrated: true }});
    syncCalibrationModalUi();
    applyPhysicalMediaBounds();
  }});
  document.getElementById('cal-reset-btn').addEventListener('click', () => {{
    saveDisplayCalibration({{ mode: 'physical', pxPerIn: DEFAULT_DESKTOP_PX_PER_IN, calibrated: false }});
    syncCalibrationModalUi();
    applyPhysicalMediaBounds();
  }});

  window.addEventListener('popstate', () => {{
    if (!lightbox.classList.contains('hidden')) closeZoom({{ fromPopstate: true }});
    else if (!calModal.classList.contains('hidden')) closeCalibrationModal({{ fromPopstate: true }});
    else if (!infoModal.classList.contains('hidden')) closeInfoModal({{ fromPopstate: true }});
    else if (state.stepsDrawerOpen) closeStepsDrawer({{ fromPopstate: true }});
    else if (state.drawerOpen) closeDrawer({{ fromPopstate: true }});
    else if (!isDesktop() && state.mapMode === 'fullscreen') setMapMode('hidden', {{ fromPopstate: true }});
  }});

  document.addEventListener('keydown', (e) => {{
    if (e.key === 'Escape') {{
      if (!lightbox.classList.contains('hidden')) closeZoom();
      else if (!calModal.classList.contains('hidden')) closeCalibrationModal();
      else if (!infoModal.classList.contains('hidden')) closeInfoModal();
      else if (state.stepsDrawerOpen) closeStepsDrawer();
      else if (state.drawerOpen) closeDrawer();
      else if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
      return;
    }}
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {{
      if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
      const tgt = e.target;
      if (tgt && tgt.closest && tgt.closest('input, textarea, select, video, [contenteditable="true"]')) return;
      if (!lightbox.classList.contains('hidden')) return;
      if (!calModal.classList.contains('hidden')) return;
      if (!infoModal.classList.contains('hidden')) return;
      if (!isDesktop() && state.mapMode === 'fullscreen') return;
      e.preventDefault();
      stepNavigation(e.key === 'ArrowDown' ? 1 : -1);
    }}
  }});

  const activeWipeObservers = [];
  function syncAllWipeStages() {{
    document.querySelectorAll('.wipe-stage').forEach(stage => {{
      const overlayImg = stage.querySelector('.wipe-overlay img');
      const overlayAnn = stage.querySelector('.ann-wipe-overlay-layer');
      if (stage.clientWidth > 0) {{
        const wPx = stage.clientWidth + 'px';
        if (overlayImg) overlayImg.style.width = wPx;
        if (overlayAnn) overlayAnn.style.width = wPx;
      }}
    }});
  }}
  window.addEventListener('resize', () => {{
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
    syncAllWipeStages();
    if (isDesktop() && state.drawerOpen) closeDrawer({{ fromPopstate: true }});
    if (!isDesktop() && state.mapMode === 'pip') setMapMode('hidden', {{ fromPopstate: true }});
    else {{
      applyPipSize();
      if (state.mapMode !== 'hidden') fitMapToViewport();
    }}
    document.body.classList.toggle('map-fullscreen-open', !isDesktop() && state.mapMode === 'fullscreen');
    if (!lightbox.classList.contains('hidden')) fitLightboxImage();
  }});
  window.addEventListener('orientationchange', () => {{
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
    syncAllWipeStages();
    if (state.mapMode !== 'hidden') setTimeout(fitMapToViewport, 120);
    if (!lightbox.classList.contains('hidden')) setTimeout(fitLightboxImage, 120);
  }});

  function statusLabel(st) {{
    if (st === 'passed') return 'Passed';
    if (st === 'in_progress') return 'In Progress';
    if (st === 'fixed') return 'Fixed';
    if (st === 'open') return 'Open';
    if (st === 'deferred') return 'Deferred';
    return String(st || 'Pending');
  }}

  function isServedUnderRunsHub() {{
    try {{
      const proto = window.location && window.location.protocol;
      if (proto !== 'http:' && proto !== 'https:') return false;
      const path = String(window.location.pathname || '');
      return /\\/(?:runs|sessions)\\/[^/]+\\//.test(path);
    }} catch (_e) {{
      return false;
    }}
  }}

  function renderChromeHeaders() {{
    const s = MODEL.stats;
    const pct = s.paths_total > 0 ? Math.round((s.paths_passed / s.paths_total) * 100) : 0;
    const showHubBack = isServedUnderRunsHub();
    const sidebarHubBack = showHubBack
      ? '<a class="hub-back-link" href="../../">&larr; All Sessions</a>'
      : '';
    const mobileHubBack = showHubBack
      ? '<a class="btn icon-btn hub-back-mobile" href="../../" aria-label="All sessions" title="All sessions">&larr;</a>'
      : '';
    const roundsPrefix = Number(s.rounds_total || 0) > 0
      ? `${{s.rounds_total}} ${{s.rounds_total === 1 ? 'round' : 'rounds'}} &middot; `
      : '';
    document.getElementById('sidebar-head').innerHTML = `
      <div class="sidebar-title-row">
        <div>
          ${{sidebarHubBack}}
          <div class="sidebar-kicker">${{esc(MODEL.platform || 'Auto Refine')}}</div>
          <h1>${{esc(MODEL.app_name || 'Comparison Report')}}</h1>
        </div>
        <div style="display:flex; gap:6px;">
          <button id="display-cal-btn" class="btn icon-btn" type="button" aria-label="Physical size calibration" title="Physical size calibration">${{rulerIconSvg()}}</button>
          <button id="info-btn" class="btn icon-btn" type="button" aria-label="Session info" title="Session info">${{infoIconSvg()}}</button>
          <button id="theme-toggle" class="btn icon-btn" type="button" aria-label="Toggle theme" title="Toggle theme">${{themeIconSvg(effectiveTheme())}}</button>
        </div>
      </div>
      <div class="sidebar-summary">${{roundsPrefix}}${{s.paths_passed}}/${{s.paths_total}} paths &middot; ${{s.defects_fixed}}/${{s.defects_total}} fixed (${{pct}}%)</div>
      <div class="progress-bar"><div class="progress-fill" style="width:${{pct}}%"></div></div>
    `;
    document.getElementById('nav-map-count').textContent = `${{s.screens_total}} screens`;

    document.getElementById('mobile-topbar').innerHTML = `
      <div class="mobile-topbar-left">
        ${{mobileHubBack}}
        <span class="mobile-app-name">${{esc(MODEL.app_name || 'Auto Refine')}}</span>
        <span class="status-dot ${{s.defects_fixed === s.defects_total ? 'passed' : 'in_progress'}}"></span>
        <span class="mobile-topbar-meta">${{s.defects_fixed}}/${{s.defects_total}} fixed</span>
      </div>
      <div class="mobile-topbar-actions">
        <button id="mobile-info-btn" class="btn icon-btn" type="button" aria-label="Session info">${{infoIconSvg()}}</button>
        <button id="mobile-theme-toggle" class="btn icon-btn" type="button" aria-label="Toggle theme">${{themeIconSvg(effectiveTheme())}}</button>
        <button id="mobile-steps-btn" class="btn icon-btn" type="button" aria-label="Exploration steps" title="Exploration steps">${{stepsIconSvg()}}</button>
      </div>
    `;

    document.getElementById('display-cal-btn').addEventListener('click', openCalibrationModal);
    document.getElementById('info-btn').addEventListener('click', openInfoModal);
    document.getElementById('mobile-info-btn').addEventListener('click', openInfoModal);
    document.getElementById('theme-toggle').addEventListener('click', toggleTheme);
    document.getElementById('mobile-theme-toggle').addEventListener('click', toggleTheme);
    document.getElementById('mobile-steps-btn').addEventListener('click', () => {{
      if (state.stepsDrawerOpen) closeStepsDrawer();
      else openStepsDrawer();
    }});
  }}

  function buildEdgeSvgPath(points, reversed) {{
    if (!points || points.length < 2) return '';
    if (reversed && points.length === 4) {{
      const [p0, c1, c2, p3] = points;
      return `M ${{p0[0]}} ${{p0[1]}} C ${{c1[0]}} ${{c1[1]}}, ${{c2[0]}} ${{c2[1]}}, ${{p3[0]}} ${{p3[1]}}`;
    }}
    let d = `M ${{points[0][0]}} ${{points[0][1]}}`;
    for (let i = 0; i < points.length - 1; i++) {{
      const p0 = points[i];
      const p1 = points[i + 1];
      const dx = (p1[0] - p0[0]) * 0.48;
      d += ` C ${{p0[0] + dx}} ${{p0[1]}}, ${{p1[0] - dx}} ${{p1[1]}}, ${{p1[0]}} ${{p1[1]}}`;
    }}
    return d;
  }}

  function stopMapAnimations() {{
    if (mapAnimRaf) {{
      cancelAnimationFrame(mapAnimRaf);
      mapAnimRaf = 0;
    }}
    if (mapInertiaRaf) {{
      cancelAnimationFrame(mapInertiaRaf);
      mapInertiaRaf = 0;
    }}
  }}

  function clampMapTransform(scale, tx, ty) {{
    const vp = document.getElementById('map-viewport');
    const layout = MODEL.graph_layout || {{ width: 640, height: 280 }};
    const vw = (vp && vp.clientWidth) ? vp.clientWidth : 640;
    const vh = (vp && vp.clientHeight) ? vp.clientHeight : 320;
    const minScale = Math.min(0.18, (state.mapFitScale || 0.25) * 0.75);
    const s = Math.min(3.0, Math.max(minScale, scale));
    const gw = (layout.width || 640) * s;
    const gh = (layout.height || 280) * s;
    const marginX = Math.min(vw * 0.48, 180);
    const marginY = Math.min(vh * 0.44, 180);
    const minTx = Math.min(vw - gw - 20, marginX - gw);
    const maxTx = Math.max(20, vw - marginX);
    const minTy = Math.min(vh - gh - 20, marginY - gh);
    const maxTy = Math.max(20, vh - marginY);
    return {{
      scale: s,
      tx: Math.min(maxTx, Math.max(minTx, tx)),
      ty: Math.min(maxTy, Math.max(minTy, ty))
    }};
  }}

  function applyMapTransform() {{
    const el = document.getElementById('map-stage-transform');
    const vp = document.getElementById('map-viewport');
    const {{ scale, tx, ty }} = state.mapTransform;
    if (el) {{
      el.style.transform = `translate3d(${{tx}}px, ${{ty}}px, 0) scale(${{scale}})`;
    }}
    if (vp) {{
      vp.style.backgroundPosition = `${{Math.round(tx)}}px ${{Math.round(ty)}}px`;
    }}
    const pctText = Math.round(scale * 100) + '%';
    const fitBtn = document.getElementById('map-zoom-fit');
    const dockScaleBtn = document.getElementById('dock-scale-fit');
    if (fitBtn) fitBtn.textContent = pctText;
    if (dockScaleBtn) dockScaleBtn.textContent = pctText;
  }}

  function animateMapTransformTo(target, durationMs = 250) {{
    stopMapAnimations();
    const clamped = clampMapTransform(target.scale, target.tx, target.ty);
    const start = {{ ...state.mapTransform }};
    const t0 = performance.now();
    const tick = (now) => {{
      const u = Math.min(1, (now - t0) / Math.max(16, durationMs));
      const ease = 1 - Math.pow(1 - u, 3);
      state.mapTransform = {{
        scale: start.scale + (clamped.scale - start.scale) * ease,
        tx: start.tx + (clamped.tx - start.tx) * ease,
        ty: start.ty + (clamped.ty - start.ty) * ease
      }};
      applyMapTransform();
      if (u < 1) {{
        mapAnimRaf = requestAnimationFrame(tick);
      }} else {{
        mapAnimRaf = 0;
      }}
    }};
    mapAnimRaf = requestAnimationFrame(tick);
  }}

  function computeMapFitTransform() {{
    const vp = document.getElementById('map-viewport');
    const layout = MODEL.graph_layout;
    if (!vp || !layout || !vp.clientWidth || !vp.clientHeight) return null;
    const gw = layout.width || 600;
    const gh = layout.height || 300;
    const pad = state.mapMode === 'pip' ? 16 : 28;
    const sheetEl = document.getElementById('map-node-sheet');
    const bottomReserve = (!isDesktop() && sheetEl && !sheetEl.classList.contains('sheet-hidden'))
      ? ((sheetEl.offsetHeight || 168) + 20)
      : 0;
    const availW = Math.max(100, vp.clientWidth - pad);
    const availH = Math.max(100, vp.clientHeight - pad - bottomReserve);
    const scale = Math.min(1.18, Math.max(0.18, Math.min(availW / gw, availH / gh)));
    state.mapFitScale = scale;
    const tx = (vp.clientWidth - gw * scale) / 2;
    const ty = (availH + pad - gh * scale) / 2;
    return {{ scale, tx, ty }};
  }}

  function fitMapToViewport(opts = {{}}) {{
    const target = computeMapFitTransform();
    if (!target) return;
    state.mapFocusedScreenId = null;
    if (opts && opts.animated) {{
      animateMapTransformTo(target, 250);
    }} else {{
      stopMapAnimations();
      state.mapTransform = target;
      applyMapTransform();
    }}
    renderMapNodeSheet();
  }}

  function zoomMapBy(factor, anchorX, anchorY) {{
    const vp = document.getElementById('map-viewport');
    if (!vp) return;
    stopMapAnimations();
    state.mapFocusedScreenId = null;
    const cx = typeof anchorX === 'number' ? anchorX : vp.clientWidth / 2;
    const cy = typeof anchorY === 'number' ? anchorY : vp.clientHeight / 2;
    const oldScale = state.mapTransform.scale;
    const nextScale = Math.min(3.0, Math.max(0.18, oldScale * factor));
    const ratio = nextScale / oldScale;
    state.mapTransform = clampMapTransform(
      nextScale,
      cx - (cx - state.mapTransform.tx) * ratio,
      cy - (cy - state.mapTransform.ty) * ratio
    );
    applyMapTransform();
    renderMapNodeSheet();
  }}

  function getRankedPathsForScreen(sid) {{
    const layout = MODEL.graph_layout || {{ nodes: [] }};
    const np = (layout.nodes || []).find(item => item.screen_id === sid);
    if (np && Array.isArray(np.path_ids) && np.path_ids.length > 0) return np.path_ids;
    return (MODEL.paths || []).filter(p =>
      p.entry_screen === sid ||
      p.focus_screen === sid ||
      (p.steps || []).some(st => st.from_screen === sid || st.to_screen === sid)
    ).map(p => p.path_id);
  }}

  function focusMapNode(sid) {{
    const vp = document.getElementById('map-viewport');
    const layout = MODEL.graph_layout || {{ nodes: [] }};
    const np = (layout.nodes || []).find(item => item.screen_id === sid);
    if (!vp || !np || !vp.clientWidth || !vp.clientHeight) return;
    const vw = vp.clientWidth;
    const vh = vp.clientHeight;
    const sheetEl = document.getElementById('map-node-sheet');
    const bottomSafe = (!isDesktop() && sheetEl && !sheetEl.classList.contains('sheet-hidden'))
      ? ((sheetEl.offsetHeight || 168) + 20)
      : 28;
    const availH = Math.max(140, vh - bottomSafe - 24);
    const focusScale = Math.min(1.5, Math.max(1.22, (vw - 72) / (np.w || 196)));
    const alreadyFocused = state.mapFocusedScreenId === sid && state.mapTransform.scale >= focusScale * 0.85;
    if (alreadyFocused) {{
      fitMapToViewport({{ animated: true }});
      return;
    }}
    state.mapFocusedScreenId = sid;
    const nodeCx = np.x + np.w / 2;
    const nodeCy = np.y + np.h / 2;
    const targetTx = vw / 2 - nodeCx * focusScale;
    const targetTy = 12 + availH / 2 - nodeCy * focusScale;
    animateMapTransformTo({{ scale: focusScale, tx: targetTx, ty: targetTy }}, 260);
    renderMapNodeSheet();
  }}

  function doubleTapMapCanvas(localX, localY) {{
    const fit = computeMapFitTransform();
    if (!fit) return;
    state.mapFocusedScreenId = null;
    if (state.mapTransform.scale > fit.scale * 1.35) {{
      animateMapTransformTo(fit, 240);
      renderMapNodeSheet();
      return;
    }}
    const nextScale = Math.min(2.2, Math.max(fit.scale * 2.1, 0.95));
    const ratio = nextScale / state.mapTransform.scale;
    const nextTx = localX - (localX - state.mapTransform.tx) * ratio;
    const nextTy = localY - (localY - state.mapTransform.ty) * ratio;
    animateMapTransformTo({{ scale: nextScale, tx: nextTx, ty: nextTy }}, 240);
    renderMapNodeSheet();
  }}

  function renderMapNodeSheet() {{
    const sheet = document.getElementById('map-node-sheet');
    if (!sheet) return;
    if (isDesktop() || state.mapMode !== 'fullscreen' || !state.mapSelectedScreenId) {{
      sheet.classList.add('sheet-hidden');
      return;
    }}
    const layout = MODEL.graph_layout || {{ nodes: [] }};
    const np = (layout.nodes || []).find(item => item.screen_id === state.mapSelectedScreenId);
    if (!np) {{
      sheet.classList.add('sheet-hidden');
      return;
    }}
    const ranked = getRankedPathsForScreen(np.screen_id);
    if (ranked.length > 0 && !ranked.includes(state.selectedPathId)) {{
      state.selectedPathId = ranked[0];
    }}
    const idx = Math.max(0, ranked.indexOf(state.selectedPathId));
    const activePid = ranked[idx] || state.selectedPathId;
    const activePath = (MODEL.paths || []).find(p => p.path_id === activePid);
    const isRoot = Boolean(np.is_root || (MODEL.root_screen && np.screen_id === MODEL.root_screen));
    const dCnt = np.defect_count || 0;
    const dLabel = dCnt === 0 ? 'No issues' : (dCnt === 1 ? '1 fix' : `${{dCnt}} fixes`);
    const pLabel = `${{ranked.length}} ${{ranked.length === 1 ? 'path' : 'paths'}}`;

    const kickerEl = document.getElementById('map-sheet-kicker');
    const titleEl = document.getElementById('map-sheet-title');
    const metaEl = document.getElementById('map-sheet-meta');
    const pathEl = document.getElementById('map-sheet-path-title');
    const focusBtn = document.getElementById('map-sheet-focus');
    const cycleBtn = document.getElementById('map-sheet-cycle');

    if (kickerEl) {{
      const baseKicker = isRoot ? 'Root Screen' : 'Screen';
      kickerEl.textContent = ranked.length > 0 ? `${{baseKicker}} \u00b7 Path ${{idx + 1}} of ${{ranked.length}}` : baseKicker;
    }}
    if (titleEl) titleEl.textContent = String(np.title || np.screen_id);
    if (metaEl) {{
      const dotCls = dCnt > 0 ? 'passed' : '';
      const directMeta = (activePath && activePath.direct_entry)
        ? '<span class="meta-sep">&middot;</span><span>Direct Entry</span>'
        : '';
      metaEl.innerHTML = `<span class="status-pill"><span class="status-dot ${{dotCls}}"></span>${{esc(dLabel)}}</span><span class="meta-sep">&middot;</span><span>${{esc(pLabel)}}</span>${{directMeta}}`;
    }}
    if (pathEl) {{
      pathEl.textContent = activePath ? (activePath.title || activePath.path_id) : (activePid || 'No associated path');
    }}
    if (focusBtn) {{
      focusBtn.textContent = (state.mapFocusedScreenId === np.screen_id) ? 'Reset Fit' : 'Focus';
    }}
    if (cycleBtn) {{
      cycleBtn.classList.toggle('hidden', ranked.length <= 1);
      cycleBtn.textContent = `Next (${{idx + 1}}/${{ranked.length}})`;
    }}
    sheet.classList.remove('sheet-hidden');
  }}

  function selectMobileMapNode(sid, allowCycle) {{
    const ranked = getRankedPathsForScreen(sid);
    if (ranked.length === 0) return;
    if (allowCycle && state.mapSelectedScreenId === sid && ranked.length > 1) {{
      const curIdx = ranked.indexOf(state.selectedPathId);
      state.selectedPathId = ranked[(curIdx + 1) % ranked.length];
    }} else {{
      state.mapSelectedScreenId = sid;
      if (!ranked.includes(state.selectedPathId)) {{
        state.selectedPathId = ranked[0];
      }}
    }}
    state.selectedScreenId = sid;
    const legendPop = document.getElementById('map-mobile-legend-popover');
    if (legendPop) legendPop.classList.add('hidden');
    renderExplorationMap();
    renderSidebarLists();
  }}

  function activateDesktopMapNode(sid) {{
    const ranked = getRankedPathsForScreen(sid);
    if (ranked.length === 0) return;
    const curIdx = ranked.indexOf(state.selectedPathId);
    const nextId = curIdx >= 0 ? ranked[(curIdx + 1) % ranked.length] : ranked[0];
    state.selectedPathId = nextId;
    state.selectedScreenId = sid;
    state.mode = 'exploration_path';
    if (state.mapMode === 'fullscreen') {{
      setMapMode('pip');
    }}
    renderApp();
    scrollReviewToTop();
  }}

  function renderExplorationMap() {{
    const svg = document.getElementById('exploration-svg');
    const layout = MODEL.graph_layout || {{ nodes: [], edges: [], width: 640, height: 280 }};
    const width = layout.width || 640;
    const height = layout.height || 280;
    svg.setAttribute('width', String(width));
    svg.setAttribute('height', String(height));
    svg.setAttribute('viewBox', `0 0 ${{width}} ${{height}}`);

    const mobMeta = document.getElementById('map-mobile-meta');
    if (mobMeta) {{
      mobMeta.textContent = `${{MODEL.stats.screens_total}} screens \u00b7 ${{MODEL.stats.paths_total}} paths`;
    }}

    const activeScreens = new Set();
    const selPath = (MODEL.paths || []).find(p => p.path_id === state.selectedPathId);
    if (selPath) {{
      if (selPath.entry_screen) activeScreens.add(selPath.entry_screen);
      if (selPath.focus_screen) activeScreens.add(selPath.focus_screen);
      (selPath.steps || []).forEach(st => {{
        if (st.from_screen) activeScreens.add(st.from_screen);
        if (st.to_screen) activeScreens.add(st.to_screen);
      }});
      const hasVisibleBridge = (layout.edges || []).some(e =>
        e.edge_kind === 'direct_entry' && (e.path_ids || []).includes(selPath.path_id)
      );
      if (hasVisibleBridge && MODEL.root_screen) activeScreens.add(MODEL.root_screen);
    }}

    let inner = `
      <defs>
        <marker id="map-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--ink-tertiary)" />
        </marker>
        <marker id="map-arrow-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--route)" />
        </marker>
        <marker id="map-arrow-direct" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 1 1.5 L 9 5 L 1 8.5 z" fill="var(--surface)" stroke="var(--ink-tertiary)" stroke-width="1.3" />
        </marker>
        <marker id="map-arrow-direct-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">
          <path d="M 1 1.5 L 9 5 L 1 8.5 z" fill="var(--surface)" stroke="var(--route)" stroke-width="1.5" />
        </marker>
        <marker id="map-arrow-return" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--return-edge)" />
        </marker>
        <marker id="map-arrow-return-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--route)" />
        </marker>
      </defs>
    `;

    const inactiveEdges = [];
    const activeEdges = [];
    (layout.edges || []).forEach(e => {{
      const isAct = Boolean(state.selectedPathId && (e.path_ids || []).includes(state.selectedPathId));
      if (isAct) activeEdges.push(e);
      else inactiveEdges.push(e);
    }});

    const drawEdge = (e, isAct) => {{
      const d = buildEdgeSvgPath(e.points, e.reversed);
      if (!d) return '';
      const kind = e.edge_kind || (e.reversed ? 'return' : 'transition');
      let stroke = isAct ? 'var(--route)' : 'var(--hairline-strong)';
      let dash = '';
      let marker = isAct ? 'url(#map-arrow-active)' : 'url(#map-arrow)';
      if (e.reversed || kind === 'self_loop') {{
        stroke = isAct ? 'var(--route)' : 'var(--return-edge)';
        dash = ' stroke-dasharray="2.5 3.5"';
        marker = isAct ? 'url(#map-arrow-return-active)' : 'url(#map-arrow-return)';
      }} else if (kind === 'direct_entry') {{
        stroke = isAct ? 'var(--route)' : 'var(--ink-tertiary)';
        dash = ' stroke-dasharray="7 4"';
        marker = isAct ? 'url(#map-arrow-direct-active)' : 'url(#map-arrow-direct)';
      }}
      const sw = isAct ? '2' : (kind === 'direct_entry' ? '1.35' : '1.2');
      const titleTag = e.action ? `<title>${{esc(e.action)}}</title>` : '';
      return `<path class="map-edge map-edge-${{esc(kind)}}" data-edge-kind="${{esc(kind)}}" d="${{d}}" fill="none" stroke="${{stroke}}" stroke-width="${{sw}}"${{dash}} marker-end="${{marker}}">${{titleTag}}</path>`;
    }};

    inactiveEdges.forEach(e => {{ inner += drawEdge(e, false); }});
    activeEdges.forEach(e => {{ inner += drawEdge(e, true); }});

    (layout.nodes || []).forEach(np => {{
      const sid = np.screen_id;
      const isAct = activeScreens.has(sid);
      const isSel = Boolean(!isDesktop() && state.mapSelectedScreenId === sid);
      const isRoot = Boolean(np.is_root || (MODEL.root_screen && sid === MODEL.root_screen));
      const dCnt = np.defect_count || 0;
      const countText = dCnt === 0 ? 'No issues' : (dCnt === 1 ? '1 fix' : `${{dCnt}} fixes`);
      const pCnt = (np.path_ids || []).length;
      const subText = pCnt > 0 ? `${{countText}} \u00b7 ${{pCnt}} ${{pCnt === 1 ? 'path' : 'paths'}}` : countText;
      const rawTitle = String(np.title || sid);
      const dispTitle = rawTitle.length > 19 ? (rawTitle.slice(0, 18) + '\u2026') : rawTitle;
      const fill = isSel ? 'var(--thumb-bg)' : 'var(--surface)';
      const stroke = isSel ? 'var(--ink)' : (isAct ? 'var(--ink)' : (isRoot ? 'var(--route)' : 'var(--hairline-strong)'));
      const sw = isSel ? '1.8' : (isAct ? '1.6' : (isRoot ? '1.3' : '1'));
      const selFrame = isSel
        ? `<rect class="map-node-sel-frame" x="${{np.x - 3.5}}" y="${{np.y - 3.5}}" width="${{np.w + 7}}" height="${{np.h + 7}}" rx="11" fill="none" stroke="var(--ink)" stroke-width="1" stroke-opacity="0.45" />`
        : '';
      const rootAccent = isRoot
        ? `<rect x="${{np.x}}" y="${{np.y}}" width="4" height="${{np.h}}" rx="2" fill="var(--route)" /><text class="map-root-badge" x="${{np.x + 12}}" y="${{np.y + 13}}" fill="var(--route)" font-size="9" font-weight="700" letter-spacing="0.06em">ROOT</text>`
        : '';
      const titleY = isRoot ? (np.y + 30) : (np.y + 24);
      const subY = isRoot ? (np.y + 46) : (np.y + 42);
      const dot = isAct ? `<circle cx="${{np.x + np.w - 13}}" cy="${{np.y + 17}}" r="3.2" fill="var(--route)" />` : '';
      inner += `
        <g class="map-node${{isRoot ? ' map-node-root' : ''}}${{isSel ? ' map-node-selected' : ''}}" data-screen="${{esc(sid)}}" data-is-root="${{isRoot ? 'true' : 'false'}}" style="cursor:pointer;">
          <title>${{esc(rawTitle)}}</title>
          ${{selFrame}}
          <rect x="${{np.x}}" y="${{np.y}}" width="${{np.w}}" height="${{np.h}}" rx="8" fill="${{fill}}" stroke="${{stroke}}" stroke-width="${{sw}}" />
          ${{rootAccent}}
          ${{dot}}
          <text x="${{np.x + 12}}" y="${{titleY}}" fill="var(--ink)" font-size="12.5" font-weight="${{isSel || isAct ? '600' : '500'}}">${{esc(dispTitle)}}</text>
          <text x="${{np.x + 12}}" y="${{subY}}" fill="var(--ink-tertiary)" font-size="11">${{esc(subText)}}</text>
        </g>
      `;
    }});

    svg.innerHTML = inner;
    svg.querySelectorAll('.map-node').forEach(node => {{
      node.addEventListener('click', () => {{
        if (window.__mapJustDragged || window.__mapHandledByPointerTap) return;
        const sid = node.getAttribute('data-screen');
        if (!isDesktop()) {{
          selectMobileMapNode(sid, true);
          return;
        }}
        activateDesktopMapNode(sid);
      }});
    }});

    const mapSelect = document.getElementById('map-path-select');
    if (mapSelect && mapSelect.options.length === 0) {{
      (MODEL.paths || []).forEach(p => {{
        const opt = document.createElement('option');
        opt.value = p.path_id;
        opt.textContent = p.title;
        mapSelect.appendChild(opt);
      }});
    }}
    if (mapSelect && state.selectedPathId) mapSelect.value = state.selectedPathId;
    renderMapNodeSheet();
  }}

  function wireMapViewport() {{
    const vp = document.getElementById('map-viewport');
    if (!vp) return;
    const activePointers = new Map();
    const capturedPointers = new Set();
    const DRAG_THRESHOLD_PX = 6;
    const DBL_TAP_MS = 240;
    const DBL_TAP_PX = 32;
    let gesture = {{
      mode: 'none',
      pointerType: 'mouse',
      startX: 0,
      startY: 0,
      origTx: 0,
      origTy: 0,
      startDist: 1,
      startScale: 1,
      startMidX: 0,
      startMidY: 0,
      movedDist: 0,
      downScreenId: null,
      downWasSecondTap: false,
      zoomAnchorX: 0,
      zoomAnchorY: 0
    }};
    let pendingTap = null;
    let velocitySamples = [];
    window.__mapJustDragged = false;
    window.__mapHandledByPointerTap = false;

    const clearPressingNode = () => {{
      vp.querySelectorAll('.map-node.map-node-pressing').forEach(el => el.classList.remove('map-node-pressing'));
    }};
    const clearPendingTap = () => {{
      if (pendingTap && pendingTap.timerId) {{
        clearTimeout(pendingTap.timerId);
      }}
      pendingTap = null;
    }};
    clearPendingMapTap = clearPendingTap;

    const commitSingleTap = (tap) => {{
      if (!tap || state.mapMode === 'hidden') return;
      if (tap.isMobile) {{
        if (tap.screenId) {{
          selectMobileMapNode(tap.screenId, true);
        }} else {{
          const legendPop = document.getElementById('map-mobile-legend-popover');
          if (legendPop) legendPop.classList.add('hidden');
          if (state.mapSelectedScreenId) {{
            state.mapSelectedScreenId = null;
            renderExplorationMap();
          }}
        }}
      }} else if (tap.screenId) {{
        activateDesktopMapNode(tap.screenId);
      }}
    }};

    const capturePointer = (pointerId) => {{
      if (capturedPointers.has(pointerId)) return;
      try {{
        if (!vp.hasPointerCapture || !vp.hasPointerCapture(pointerId)) {{
          vp.setPointerCapture(pointerId);
        }}
        capturedPointers.add(pointerId);
      }} catch (_err) {{}}
    }};
    const releasePointer = (pointerId) => {{
      if (!capturedPointers.has(pointerId)) return;
      capturedPointers.delete(pointerId);
      try {{
        if (!vp.hasPointerCapture || vp.hasPointerCapture(pointerId)) {{
          vp.releasePointerCapture(pointerId);
        }}
      }} catch (_err) {{}}
    }};
    const getTwoPointers = () => Array.from(activePointers.values()).slice(0, 2);
    const beginPinch = () => {{
      clearPendingTap();
      clearPressingNode();
      const [p1, p2] = getTwoPointers();
      const rect = vp.getBoundingClientRect();
      gesture.mode = 'pinch';
      gesture.downWasSecondTap = false;
      gesture.startDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
      gesture.startScale = state.mapTransform.scale;
      gesture.origTx = state.mapTransform.tx;
      gesture.origTy = state.mapTransform.ty;
      gesture.startMidX = (p1.x + p2.x) / 2 - rect.left;
      gesture.startMidY = (p1.y + p2.y) / 2 - rect.top;
      gesture.movedDist = DRAG_THRESHOLD_PX;
      state.mapFocusedScreenId = null;
      vp.classList.add('dragging');
      for (const pid of activePointers.keys()) capturePointer(pid);
    }};
    const beginPan = (pt) => {{
      gesture.mode = 'pan';
      gesture.startX = pt.x;
      gesture.startY = pt.y;
      gesture.origTx = state.mapTransform.tx;
      gesture.origTy = state.mapTransform.ty;
      gesture.startScale = state.mapTransform.scale;
    }};

    const startMapInertia = (vx, vy) => {{
      const speed = Math.hypot(vx, vy);
      if (speed < 0.14) return;
      let curVx = Math.max(-2.4, Math.min(2.4, vx));
      let curVy = Math.max(-2.4, Math.min(2.4, vy));
      let lastT = performance.now();
      const tick = (now) => {{
        const dt = Math.min(32, Math.max(4, now - lastT));
        lastT = now;
        const decay = Math.pow(0.92, dt / 16);
        curVx *= decay;
        curVy *= decay;
        const next = clampMapTransform(
          state.mapTransform.scale,
          state.mapTransform.tx + curVx * dt,
          state.mapTransform.ty + curVy * dt
        );
        if (Math.abs(next.tx - state.mapTransform.tx) < 0.04) curVx = 0;
        if (Math.abs(next.ty - state.mapTransform.ty) < 0.04) curVy = 0;
        state.mapTransform = next;
        applyMapTransform();
        if (Math.hypot(curVx, curVy) > 0.03) {{
          mapInertiaRaf = requestAnimationFrame(tick);
        }} else {{
          mapInertiaRaf = 0;
        }}
      }};
      mapInertiaRaf = requestAnimationFrame(tick);
    }};

    vp.addEventListener('pointerdown', (e) => {{
      if (e.target && e.target.closest && e.target.closest('#map-node-sheet, #map-mobile-legend-popover, button')) return;
      if (e.button !== 0 && e.pointerType === 'mouse') return;
      stopMapAnimations();
      activePointers.set(e.pointerId, {{ x: e.clientX, y: e.clientY }});
      if (activePointers.size === 1) {{
        const now = performance.now();
        const rect = vp.getBoundingClientRect();
        const lx = e.clientX - rect.left;
        const ly = e.clientY - rect.top;
        const nodeEl = (e.target && e.target.closest) ? e.target.closest('.map-node') : null;
        gesture.pointerType = e.pointerType || 'mouse';
        gesture.downScreenId = nodeEl ? nodeEl.getAttribute('data-screen') : null;
        gesture.movedDist = 0;
        velocitySamples = [{{ t: now, x: e.clientX, y: e.clientY }}];
        const useDeferredTap = !isDesktop() || gesture.pointerType === 'touch';
        if (pendingTap) {{
          const dtTap = now - pendingTap.time;
          const distTap = Math.hypot(lx - pendingTap.x, ly - pendingTap.y);
          const sameTarget = pendingTap.screenId === gesture.downScreenId;
          if (useDeferredTap && dtTap <= DBL_TAP_MS && distTap <= DBL_TAP_PX && sameTarget) {{
            clearPendingTap();
            gesture.downWasSecondTap = true;
            gesture.zoomAnchorX = lx;
            gesture.zoomAnchorY = ly;
          }} else {{
            const prev = pendingTap;
            clearPendingTap();
            commitSingleTap(prev);
            gesture.downWasSecondTap = false;
          }}
        }} else {{
          gesture.downWasSecondTap = false;
        }}
        clearPressingNode();
        if (useDeferredTap && gesture.downScreenId) {{
          const activeNode = vp.querySelector(`.map-node[data-screen="${{gesture.downScreenId}}"]`);
          if (activeNode) activeNode.classList.add('map-node-pressing');
        }}
        beginPan({{ x: e.clientX, y: e.clientY }});
      }} else if (activePointers.size >= 2) {{
        beginPinch();
      }}
    }});

    window.addEventListener('pointermove', (e) => {{
      if (!activePointers.has(e.pointerId)) return;
      activePointers.set(e.pointerId, {{ x: e.clientX, y: e.clientY }});
      if (activePointers.size >= 2) {{
        if (gesture.mode !== 'pinch') beginPinch();
        else {{
          vp.classList.add('dragging');
          for (const pid of activePointers.keys()) capturePointer(pid);
        }}
        const [p1, p2] = getTwoPointers();
        const rect = vp.getBoundingClientRect();
        const curDist = Math.max(10, Math.hypot(p2.x - p1.x, p2.y - p1.y));
        const curMidX = (p1.x + p2.x) / 2 - rect.left;
        const curMidY = (p1.y + p2.y) / 2 - rect.top;
        const nextScale = gesture.startScale * (curDist / gesture.startDist);
        const ratio = nextScale / gesture.startScale;
        state.mapTransform = clampMapTransform(
          nextScale,
          curMidX - (gesture.startMidX - gesture.origTx) * ratio,
          curMidY - (gesture.startMidY - gesture.origTy) * ratio
        );
        gesture.movedDist = Math.max(gesture.movedDist, DRAG_THRESHOLD_PX);
        applyMapTransform();
      }} else if (activePointers.size === 1 && (gesture.mode === 'pan' || gesture.mode === 'one_thumb_zoom')) {{
        const dx = e.clientX - gesture.startX;
        const dy = e.clientY - gesture.startY;
        gesture.movedDist = Math.max(gesture.movedDist, Math.hypot(dx, dy));
        if (gesture.movedDist >= DRAG_THRESHOLD_PX) {{
          clearPressingNode();
          capturePointer(e.pointerId);
          vp.classList.add('dragging');
          state.mapFocusedScreenId = null;
          if (gesture.downWasSecondTap && (!isDesktop() || gesture.pointerType === 'touch')) {{
            gesture.mode = 'one_thumb_zoom';
            const factor = Math.exp(dy * 0.0085);
            const nextScale = gesture.startScale * factor;
            const ratio = nextScale / gesture.startScale;
            state.mapTransform = clampMapTransform(
              nextScale,
              gesture.zoomAnchorX - (gesture.zoomAnchorX - gesture.origTx) * ratio,
              gesture.zoomAnchorY - (gesture.zoomAnchorY - gesture.origTy) * ratio
            );
            applyMapTransform();
          }} else {{
            const now = performance.now();
            velocitySamples.push({{ t: now, x: e.clientX, y: e.clientY }});
            while (velocitySamples.length > 2 && now - velocitySamples[0].t > 85) {{
              velocitySamples.shift();
            }}
            state.mapTransform = clampMapTransform(
              state.mapTransform.scale,
              gesture.origTx + dx,
              gesture.origTy + dy
            );
            applyMapTransform();
          }}
        }}
      }}
    }});

    const endPointer = (e, isCancel) => {{
      if (!activePointers.has(e.pointerId)) return;
      activePointers.delete(e.pointerId);
      releasePointer(e.pointerId);
      if (isCancel) {{
        clearPendingTap();
        clearPressingNode();
        if (activePointers.size === 0) {{
          gesture.mode = 'none';
          gesture.downWasSecondTap = false;
          vp.classList.remove('dragging');
        }}
        return;
      }}
      if (activePointers.size >= 2) {{
        beginPinch();
      }} else if (activePointers.size === 1) {{
        const remaining = Array.from(activePointers.values())[0];
        gesture.downWasSecondTap = false;
        beginPan(remaining);
      }} else {{
        const endedMode = gesture.mode;
        const moved = gesture.movedDist;
        const sid = gesture.downScreenId;
        const wasSecondTap = gesture.downWasSecondTap;
        const pType = gesture.pointerType;
        gesture.mode = 'none';
        gesture.downWasSecondTap = false;
        vp.classList.remove('dragging');
        clearPressingNode();
        if (moved >= DRAG_THRESHOLD_PX) {{
          window.__mapJustDragged = true;
          setTimeout(() => {{ window.__mapJustDragged = false; }}, 80);
          clearPendingTap();
          if (endedMode === 'pan' && velocitySamples.length >= 2) {{
            const first = velocitySamples[0];
            const last = velocitySamples[velocitySamples.length - 1];
            const dt = Math.max(8, last.t - first.t);
            startMapInertia((last.x - first.x) / dt, (last.y - first.y) / dt);
          }}
        }} else if (!isDesktop() || pType === 'touch') {{
          window.__mapHandledByPointerTap = true;
          setTimeout(() => {{ window.__mapHandledByPointerTap = false; }}, 40);
          const rect = vp.getBoundingClientRect();
          const lx = e.clientX - rect.left;
          const ly = e.clientY - rect.top;
          if (wasSecondTap) {{
            clearPendingTap();
            if (sid) focusMapNode(sid);
            else doubleTapMapCanvas(lx, ly);
          }} else {{
            clearPendingTap();
            const tapRecord = {{
              timerId: 0,
              time: performance.now(),
              x: lx,
              y: ly,
              screenId: sid,
              isMobile: !isDesktop()
            }};
            tapRecord.timerId = setTimeout(() => {{
              if (pendingTap === tapRecord) {{
                pendingTap = null;
                commitSingleTap(tapRecord);
              }}
            }}, DBL_TAP_MS);
            pendingTap = tapRecord;
          }}
        }}
      }}
    }};
    window.addEventListener('pointerup', (e) => endPointer(e, false));
    window.addEventListener('pointercancel', (e) => endPointer(e, true));
    vp.addEventListener('dblclick', (e) => {{
      e.preventDefault();
      if (!isDesktop()) return;
      if (e.target && e.target.closest && e.target.closest('.map-node, button, #map-node-sheet, #map-mobile-legend-popover')) return;
      const rect = vp.getBoundingClientRect();
      doubleTapMapCanvas(e.clientX - rect.left, e.clientY - rect.top);
    }});
    [document.getElementById('map-view'), document.getElementById('mobile-dock')].forEach(root => {{
      if (!root) return;
      root.addEventListener('touchmove', (e) => {{
        if (state.mapMode === 'fullscreen' && !isDesktop()) e.preventDefault();
      }}, {{ passive: false }});
      root.addEventListener('touchend', (e) => {{
        if (e.target && e.target.closest && e.target.closest('button, select, a, input, label, summary')) return;
        e.preventDefault();
      }}, {{ passive: false }});
      root.addEventListener('dblclick', (e) => {{
        e.preventDefault();
      }}, {{ passive: false }});
      ['gesturestart', 'gesturechange', 'gestureend'].forEach(evtName => {{
        root.addEventListener(evtName, (e) => e.preventDefault(), {{ passive: false }});
      }});
    }});
    vp.addEventListener('wheel', (e) => {{
      e.preventDefault();
      const rect = vp.getBoundingClientRect();
      const factor = e.deltaY < 0 ? 1.12 : 0.89;
      zoomMapBy(factor, e.clientX - rect.left, e.clientY - rect.top);
    }}, {{ passive: false }});
  }}

  function wirePipResize() {{
    const mapView = document.getElementById('map-view');
    if (!mapView) return;
    mapView.querySelectorAll('[data-pip-resize]').forEach(handle => {{
      const edge = handle.getAttribute('data-pip-resize');
      let resizing = false;
      let startX = 0;
      let startY = 0;
      let startW = 400;
      let startH = 256;

      handle.addEventListener('pointerdown', (e) => {{
        if (state.mapMode !== 'pip' || !isDesktop()) return;
        if (e.button !== 0 && e.pointerType === 'mouse') return;
        e.preventDefault();
        e.stopPropagation();
        const rect = mapView.getBoundingClientRect();
        resizing = true;
        startX = e.clientX;
        startY = e.clientY;
        startW = rect.width;
        startH = rect.height;
        try {{ handle.setPointerCapture(e.pointerId); }} catch (_err) {{}}
      }});

      handle.addEventListener('pointermove', (e) => {{
        if (!resizing) return;
        let nextW = startW;
        let nextH = startH;
        if (edge === 'nw' || edge === 'w') nextW = startW + (startX - e.clientX);
        if (edge === 'nw' || edge === 'n') nextH = startH + (startY - e.clientY);
        state.pipSize = clampPipSize(nextW, nextH);
        applyPipSize();
        fitMapToViewport();
      }});

      const endResize = (e) => {{
        if (!resizing) return;
        resizing = false;
        try {{ handle.releasePointerCapture(e.pointerId); }} catch (_err) {{}}
        fitMapToViewport();
      }};
      handle.addEventListener('pointerup', endResize);
      handle.addEventListener('pointercancel', endResize);
    }});
  }}

  function setMapMode(nextMode, opts = {{}}) {{
    const prevMode = state.mapMode;
    let resolved = nextMode;
    if (!isDesktop() && resolved === 'pip') resolved = 'hidden';
    state.mapMode = resolved;

    if (!isDesktop()) {{
      if (prevMode !== 'fullscreen' && resolved === 'fullscreen' && !opts.fromPopstate) {{
        pushOverlayHistory();
      }} else if (prevMode === 'fullscreen' && resolved !== 'fullscreen' && !opts.fromPopstate) {{
        popOverlayHistoryIfNeeded();
      }}
    }}

    if (resolved === 'fullscreen') closeDrawer({{ fromPopstate: true }});

    const appShell = document.querySelector('.app-shell');
    const reviewView = document.getElementById('review-view');
    const mapView = document.getElementById('map-view');
    const navMapBtn = document.getElementById('nav-map-btn');
    const navMapCount = document.getElementById('nav-map-count');
    const dockReview = document.getElementById('dock-review-controls');
    const dockMap = document.getElementById('dock-map-controls');

    mapView.classList.remove('hidden', 'pip', 'fullscreen');
    appShell.classList.toggle('has-pip', resolved === 'pip');

    if (resolved === 'hidden') {{
      stopMapAnimations();
      clearPendingMapTap();
      state.mapSelectedScreenId = null;
      state.mapFocusedScreenId = null;
      const legendPop = document.getElementById('map-mobile-legend-popover');
      if (legendPop) legendPop.classList.add('hidden');
      renderMapNodeSheet();
      mapView.classList.add('hidden');
      reviewView.classList.remove('hidden');
      navMapBtn.classList.remove('active');
      navMapCount.textContent = `${{MODEL.stats.screens_total}} screens`;
      dockReview.classList.remove('hidden');
      dockMap.classList.add('hidden');
    }} else if (resolved === 'pip') {{
      mapView.classList.add('pip');
      reviewView.classList.remove('hidden');
      navMapBtn.classList.add('active');
      navMapCount.textContent = 'PiP';
      dockReview.classList.remove('hidden');
      dockMap.classList.add('hidden');
      applyPipSize();
      renderExplorationMap();
      fitMapToViewport();
      requestAnimationFrame(fitMapToViewport);
    }} else {{
      mapView.classList.add('fullscreen');
      if (isDesktop()) reviewView.classList.add('hidden');
      else reviewView.classList.remove('hidden');
      navMapBtn.classList.add('active');
      navMapCount.textContent = 'Full';
      dockReview.classList.add('hidden');
      dockMap.classList.remove('hidden');
      applyPipSize();
      renderExplorationMap();
      fitMapToViewport();
      requestAnimationFrame(fitMapToViewport);
    }}
    if (resolved === 'hidden') applyPipSize();
    document.body.classList.toggle('map-fullscreen-open', !isDesktop() && resolved === 'fullscreen');
    updateTopMapButtonLabel();
  }}

  function updateTopMapButtonLabel() {{
    const topBtn = document.getElementById('top-map-btn');
    if (!topBtn) return;
    if (state.mapMode === 'pip') topBtn.textContent = 'Hide Map';
    else if (state.mapMode === 'fullscreen') topBtn.textContent = 'PiP Map';
    else topBtn.textContent = 'Show Map';
  }}

  function scrollReviewToTop() {{
    const stagePane = document.getElementById('stage-pane');
    if (isDesktop() && stagePane) stagePane.scrollTo({{ top: 0 }});
    else window.scrollTo({{ top: 0 }});
  }}

  function renderAnnotationBoxesHtml(annotations, sideFilter, opts = {{}}) {{
    const list = Array.isArray(annotations) ? annotations : [];
    const xScale = typeof opts.xScale === 'number' ? opts.xScale : 1.0;
    const xOffset = typeof opts.xOffset === 'number' ? opts.xOffset : 0.0;
    const forceAfter = Boolean(opts.isAfterVariant);
    let auditNum = 0;
    let diffNum = 0;
    let out = '';
    list.forEach((ann) => {{
      const isDiff = ann.source === 'diff';
      const numIdx = isDiff ? diffNum++ : auditNum++;
      const aSide = (ann.side || 'both');
      if (sideFilter && sideFilter !== 'all' && aSide !== 'both' && aSide !== sideFilter) return;
      const isAfter = !isDiff && (forceAfter || aSide === 'after');
      const leftPct = (xOffset + (Number(ann.x) || 0) * xScale) * 100;
      const topPct = (Number(ann.y) || 0) * 100;
      const widthPct = Math.max(1, (Number(ann.w) || 0.02) * xScale * 100);
      const heightPct = Math.max(1, (Number(ann.h) || 0.02) * 100);
      const topEdgeCls = (Number(ann.y) || 0) < 0.05 ? 'ann-top-edge' : '';
      const srcCls = isDiff ? 'ann-src-diff' : 'ann-src-audit';
      const sideCls = isAfter ? 'ann-after' : '';
      const annKey = isDiff ? `diff-${{numIdx}}` : `audit-${{numIdx}}`;
      const badgeText = isDiff ? `\u0394${{numIdx + 1}}` : `${{numIdx + 1}}`;
      const titleAttr = ann.label ? ` title="${{esc(ann.label)}}"` : '';
      out += `<div class="ann-box ${{srcCls}} ${{sideCls}} ${{topEdgeCls}}" data-ann-idx="${{annKey}}" style="left:${{leftPct.toFixed(3)}}%; top:${{topPct.toFixed(3)}}%; width:${{widthPct.toFixed(3)}}%; height:${{heightPct.toFixed(3)}}%;"${{titleAttr}}><span class="ann-badge">${{badgeText}}</span></div>`;
    }});
    return out;
  }}

  function renderAnnotationLegendHtml(annotations) {{
    const list = Array.isArray(annotations) ? annotations : [];
    const auditItems = list.filter((ann) => ann && ann.source !== 'diff');
    if (auditItems.length === 0) return '';
    const chipsHtml = auditItems.map((ann, numIdx) => {{
      const isAfter = ann.side === 'after';
      const sideCls = isAfter ? 'ann-after' : '';
      const annKey = `audit-${{numIdx}}`;
      const badgeText = `${{numIdx + 1}}`;
      const tag = ann.side === 'before' ? 'Before: ' : (ann.side === 'after' ? 'After: ' : '');
      const label = ann.label || `Region #${{numIdx + 1}}`;
      return `<button class="ann-chip ann-src-audit ${{sideCls}}" type="button" data-ann-chip-idx="${{annKey}}"><span class="ann-chip-num">${{badgeText}}</span><span>${{esc(tag + label)}}</span><span class="ann-src-tag">AI</span></button>`;
    }}).join('');
    return `<div class="ann-legend ann-legend-audit-only" aria-label="Annotated Regions">${{chipsHtml}}</div>`;
  }}

  function resolveMediaPhysicalCssSize(wPx, hPx) {{
    const cal = state.displayCal || loadDisplayCalibration();
    const pxPerIn = Number(cal.pxPerIn) || DEFAULT_DESKTOP_PX_PER_IN;
    const dd = MODEL.device_display;
    const iw = Number(wPx) || (dd ? Number(dd.width_px) : 0) || 1206;
    const ih = Number(hPx) || (dd ? Number(dd.height_px) : 0) || 2622;
    let wIn = 0;
    let hIn = 0;
    if (dd && dd.physical_width_mm && dd.physical_height_mm) {{
      const baseWIn = Number(dd.physical_width_mm) / 25.4;
      const baseHIn = Number(dd.physical_height_mm) / 25.4;
      const mediaLandscape = iw > ih;
      const devLandscape = baseWIn > baseHIn;
      const physWIn = (mediaLandscape !== devLandscape) ? baseHIn : baseWIn;
      const physHIn = (mediaLandscape !== devLandscape) ? baseWIn : baseHIn;
      wIn = physWIn;
      hIn = physWIn * (ih / Math.max(1, iw));
      if (Math.abs((iw / Math.max(1, ih)) - (physWIn / Math.max(0.1, physHIn))) < 0.08) {{
        hIn = physHIn;
      }}
    }} else if (dd && dd.ppi) {{
      wIn = iw / Number(dd.ppi);
      hIn = ih / Number(dd.ppi);
    }} else {{
      const fallbackPpi = String(MODEL.platform || '').toLowerCase().includes('ios') ? 460.0 : 220.0;
      wIn = iw / fallbackPpi;
      hIn = ih / fallbackPpi;
    }}
    return {{
      wCss: Math.max(120, wIn * pxPerIn),
      hCss: Math.max(120, hIn * pxPerIn),
      aspect: iw / Math.max(1, ih)
    }};
  }}

  function applyPhysicalMediaBounds() {{
    const stagePane = document.getElementById('stage-pane');
    const contentEl = document.getElementById('stage-review-content');
    if (!contentEl) return;
    const cal = state.displayCal || loadDisplayCalibration();
    const boxes = contentEl.querySelectorAll('[data-media-box]');
    if (isMobileLayout() || cal.mode === 'fit') {{
      boxes.forEach(box => {{
        const kind = box.getAttribute('data-media-kind');
        if (kind === 'side') {{
          box.classList.remove('phys-bounded');
          box.style.removeProperty('--side-col-max');
        }} else {{
          box.style.maxWidth = '';
          box.style.width = '';
        }}
        const wrap = box.closest('.compare-section');
        if (wrap) {{
          wrap.querySelectorAll('.wipe-range, .wipe-captions, .video-controls').forEach(el => {{
            el.style.maxWidth = '';
          }});
        }}
      }});
      syncAllWipeStages();
      return;
    }}

    const availW = Math.max(260, contentEl.clientWidth - 4);
    const paneH = stagePane ? stagePane.clientHeight : window.innerHeight;
    const availH = Math.max(260, paneH - 180);

    boxes.forEach(box => {{
      const kind = box.getAttribute('data-media-kind');
      const wPx = Number(box.getAttribute('data-media-w') || 0);
      const hPx = Number(box.getAttribute('data-media-h') || 0);
      const phys = resolveMediaPhysicalCssSize(wPx, hPx);

      if (kind === 'side') {{
        const colAvailW = Math.max(160, (availW - 14) / 2);
        const s = Math.min(1.0, colAvailW / phys.wCss, availH / phys.hCss);
        const targetColW = Math.max(150, Math.round(phys.wCss * s));
        box.classList.add('phys-bounded');
        box.style.setProperty('--side-col-max', `${{targetColW}}px`);
      }} else if (kind === 'stitched') {{
        const bw = Math.max(0.2, Math.min(0.8, Number(box.getAttribute('data-before-w') || 0.496)));
        const oneWPx = wPx > 0 ? Math.round(wPx * bw) : 0;
        const onePhys = resolveMediaPhysicalCssSize(oneWPx, hPx);
        const totalPhysW = onePhys.wCss / bw;
        const totalPhysH = (wPx > 0 && hPx > 0) ? (totalPhysW * (hPx / wPx)) : onePhys.hCss;
        const oneScale = Math.min(1.0, availW / totalPhysW, availH / totalPhysH);
        const targetTotalW = Math.max(220, Math.round(totalPhysW * oneScale));
        box.style.maxWidth = `${{targetTotalW}}px`;
        const wrap = box.closest('.compare-section');
        if (wrap) {{
          wrap.querySelectorAll('.video-controls').forEach(el => {{
            el.style.maxWidth = `${{targetTotalW}}px`;
          }});
        }}
      }} else {{
        const s = Math.min(1.0, availW / phys.wCss, availH / phys.hCss);
        const targetW = Math.max(160, Math.round(phys.wCss * s));
        box.style.maxWidth = `${{targetW}}px`;
        const wrap = box.closest('.compare-section, .entrance-single-wrap');
        if (wrap) {{
          wrap.querySelectorAll('.wipe-range, .wipe-captions, .video-controls').forEach(el => {{
            el.style.maxWidth = `${{targetW}}px`;
          }});
        }}
      }}
    }});
    syncAllWipeStages();
  }}

  function renderSingleEntranceHtml(key, imgRel, imgSize) {{
    const iw = (Array.isArray(imgSize) && imgSize[0]) ? imgSize[0] : '';
    const ih = (Array.isArray(imgSize) && imgSize[1]) ? imgSize[1] : '';
    return `
      <div class="entrance-single-wrap">
        <div class="media-img-wrap" data-media-box="1" data-media-kind="single" data-media-w="${{esc(iw)}}" data-media-h="${{esc(ih)}}">
          <img class="entrance-single-frame" src="${{esc(imgRel)}}" alt="Entrance overview preview" draggable="false" data-zoom-src="${{esc(imgRel)}}" data-ann-key="${{esc(key)}}" data-ann-side="after" />
        </div>
        <div class="muted" style="text-align:center;">Unchanged across campaign &mdash; showing representative entrance frame.</div>
      </div>
    `;
  }}

  function renderImageComparisonHtml(key, beforeRel, afterRel, beforeLabel, afterLabel, annotations = [], beforeSize = null, afterSize = null) {{
    const anns = Array.isArray(annotations) ? annotations : [];
    window.__annRegistry[key] = anns;
    const refSize = (Array.isArray(afterSize) && afterSize[0] && afterSize[1])
      ? afterSize
      : ((Array.isArray(beforeSize) && beforeSize[0] && beforeSize[1]) ? beforeSize : null);
    const mw = refSize ? refSize[0] : '';
    const mh = refSize ? refSize[1] : '';
    const mode = state.compareModes[key] || 'wipe';
    const hasBoth = Boolean(beforeRel && afterRel);
    const hasAudit = anns.some(a => (a.source || 'audit') === 'audit');
    const hasDiff = anns.some(a => a.source === 'diff');
    const scopeCls = annScopeClassNames(key, hasAudit, hasDiff);
    const annControls = renderAnnToggleControlsHtml(key, hasAudit, hasDiff);
    const controls = hasBoth ? `
      <div class="compare-toolbar">
        <span class="micro-label">Before &amp; After</span>
        <div class="compare-toolbar-right">
          ${{annControls}}
          <div class="segmented segmented-sm" role="group" aria-label="Image Comparison Mode">
            <button class="seg-btn ${{mode === 'wipe' ? 'active' : ''}}" type="button" data-cmp-key="${{esc(key)}}" data-cmp-mode="wipe">Wipe Slider</button>
            <button class="seg-btn ${{mode === 'side' ? 'active' : ''}}" type="button" data-cmp-key="${{esc(key)}}" data-cmp-mode="side">Side-by-Side</button>
          </div>
        </div>
      </div>
    ` : (annControls ? `
      <div class="compare-toolbar">
        <span class="micro-label">Snapshot</span>
        <div class="compare-toolbar-right">${{annControls}}</div>
      </div>
    ` : '');
    const legendHtml = renderAnnotationLegendHtml(anns);

    if (hasBoth && mode === 'wipe') {{
      const wipeBeforeAnns = renderAnnotationBoxesHtml(anns, 'before', {{ isAfterVariant: false }});
      const wipeAfterAnns = renderAnnotationBoxesHtml(anns, 'after', {{ isAfterVariant: true }});
      return `
        <div class="compare-section ${{scopeCls}}" data-ann-scope="${{esc(key)}}">
          ${{controls}}
          <div class="wipe-stage" data-media-box="1" data-media-kind="wipe" data-media-w="${{esc(mw)}}" data-media-h="${{esc(mh)}}" data-wipe-stage="${{esc(key)}}" data-before-src="${{esc(beforeRel)}}" data-after-src="${{esc(afterRel)}}" data-before-label="${{esc(beforeLabel)}}" data-after-label="${{esc(afterLabel)}}" data-ann-key="${{esc(key)}}">
            <img class="base-img" src="${{esc(afterRel)}}" alt="${{esc(afterLabel)}}" draggable="false" />
            ${{wipeAfterAnns ? `<div class="ann-layer">${{wipeAfterAnns}}</div>` : ''}}
            <div class="wipe-overlay" style="width:50%;">
              <img src="${{esc(beforeRel)}}" alt="${{esc(beforeLabel)}}" draggable="false" />
              ${{wipeBeforeAnns ? `<div class="ann-wipe-overlay-layer">${{wipeBeforeAnns}}</div>` : ''}}
            </div>
            <div class="wipe-divider" style="left:50%;" aria-hidden="true"></div>
          </div>
          <input class="wipe-range" type="range" min="0" max="100" value="50" data-wipe-input="${{esc(key)}}" aria-label="Before and After wipe slider" />
          <div class="wipe-captions">
            <span>Left: ${{esc(beforeLabel)}}</span>
            <span>Right: ${{esc(afterLabel)}}</span>
          </div>
          ${{legendHtml}}
        </div>
      `;
    }}

    const sideBeforeAnns = renderAnnotationBoxesHtml(anns, 'before', {{ isAfterVariant: false }});
    const sideAfterAnns = renderAnnotationBoxesHtml(anns, 'after', {{ isAfterVariant: true }});
    return `
      <div class="compare-section ${{scopeCls}}" data-ann-scope="${{esc(key)}}">
        ${{controls}}
        <div class="side-grid" data-media-box="1" data-media-kind="side" data-media-w="${{esc(mw)}}" data-media-h="${{esc(mh)}}">
          <div class="media-frame">
            <div class="media-frame-label">${{esc(beforeLabel)}}</div>
            ${{beforeRel ? `<div class="media-img-wrap"><img src="${{esc(beforeRel)}}" alt="${{esc(beforeLabel)}}" draggable="false" data-zoom-src="${{esc(beforeRel)}}" data-ann-key="${{esc(key)}}" data-ann-side="before" data-pair-before="${{esc(beforeRel)}}" data-pair-after="${{esc(afterRel)}}" data-pair-before-label="${{esc(beforeLabel)}}" data-pair-after-label="${{esc(afterLabel)}}" />${{sideBeforeAnns ? `<div class="ann-layer">${{sideBeforeAnns}}</div>` : ''}}</div>` : '<div class="muted">No image recorded</div>'}}
          </div>
          <div class="media-frame">
            <div class="media-frame-label">${{esc(afterLabel)}}</div>
            ${{afterRel ? `<div class="media-img-wrap"><img src="${{esc(afterRel)}}" alt="${{esc(afterLabel)}}" draggable="false" data-zoom-src="${{esc(afterRel)}}" data-ann-key="${{esc(key)}}" data-ann-side="after" data-pair-before="${{esc(beforeRel)}}" data-pair-after="${{esc(afterRel)}}" data-pair-before-label="${{esc(beforeLabel)}}" data-pair-after-label="${{esc(afterLabel)}}" />${{sideAfterAnns ? `<div class="ann-layer">${{sideAfterAnns}}</div>` : ''}}</div>` : '<div class="muted">No image recorded</div>'}}
          </div>
        </div>
        ${{legendHtml}}
      </div>
    `;
  }}

  function renderDefectCardHtml(d, showPathJump, showRoundJump = true) {{
    const catLabel = d.category === 'motion' ? 'Motion & Transition' : 'Static Layout';
    const cmpKey = `defect-${{d.path_id}}-${{d.defect_id}}`;
    const vidKey = `vid-${{d.path_id}}-${{d.defect_id}}`;
    const anns = Array.isArray(d.annotations) ? d.annotations : [];
    const hasAudit = anns.some(a => (a.source || 'audit') === 'audit');
    const hasDiff = anns.some(a => a.source === 'diff');
    const scopeCls = annScopeClassNames(cmpKey, hasAudit, hasDiff);
    const annControls = renderAnnToggleControlsHtml(cmpKey, hasAudit, hasDiff);
    let motionHtml = '';
    if (d.category === 'motion') {{
      if (d.compare_video_rel) {{
        const vl = d.compare_video_layout || {{ before_x: 0.0, before_w: 0.496, after_x: 0.504, after_w: 0.496 }};
        const cvSize = Array.isArray(d.compare_video_size) ? d.compare_video_size : [];
        const vidBeforeBoxes = renderAnnotationBoxesHtml(anns, 'before', {{ xScale: vl.before_w, xOffset: vl.before_x, isAfterVariant: false }});
        const vidAfterBoxes = renderAnnotationBoxesHtml(anns, 'after', {{ xScale: vl.after_w, xOffset: vl.after_x, isAfterVariant: true }});
        const vidBoxes = vidBeforeBoxes + vidAfterBoxes;
        motionHtml = `
          <div class="compare-section video-stage ${{scopeCls}}" data-ann-scope="${{esc(cmpKey)}}">
            <div class="compare-toolbar">
              <span class="micro-label">Motion Comparison &middot; Left: Before &middot; Right: After</span>
              ${{annControls ? `<div class="compare-toolbar-right">${{annControls}}</div>` : ''}}
            </div>
            <div class="video-canvas-wrap" data-media-box="1" data-media-kind="stitched" data-media-w="${{esc(cvSize[0] || '')}}" data-media-h="${{esc(cvSize[1] || '')}}" data-before-w="${{esc(vl.before_w)}}">
              <video id="${{esc(vidKey)}}" src="${{esc(d.compare_video_rel)}}" controls loop playsinline webkit-playsinline muted preload="metadata"></video>
              ${{vidBoxes ? `<div class="ann-layer">${{vidBoxes}}</div>` : ''}}
            </div>
            <div class="video-controls">
              <button class="btn" type="button" data-vid-toggle="${{esc(vidKey)}}">Play / Pause</button>
              <div class="segmented segmented-sm" role="group" aria-label="Playback speed">
                <button class="seg-btn" type="button" data-vid-speed="${{esc(vidKey)}}" data-rate="0.25">0.25&times;</button>
                <button class="seg-btn" type="button" data-vid-speed="${{esc(vidKey)}}" data-rate="0.5">0.5&times;</button>
                <button class="seg-btn active" type="button" data-vid-speed="${{esc(vidKey)}}" data-rate="1">1&times;</button>
              </div>
            </div>
            ${{renderAnnotationLegendHtml(anns)}}
          </div>
        `;
      }} else if (d.before.video_rel || d.after.video_rel) {{
        const vidB = renderAnnotationBoxesHtml(anns, 'before', {{ isAfterVariant: false }});
        const vidA = renderAnnotationBoxesHtml(anns, 'after', {{ isAfterVariant: true }});
        const vSize = (Array.isArray(d.after.video_size) && d.after.video_size[0])
          ? d.after.video_size
          : (Array.isArray(d.before.video_size) ? d.before.video_size : []);
        motionHtml = `
          <div class="compare-section video-stage ${{scopeCls}}" data-ann-scope="${{esc(cmpKey)}}">
            ${{annControls ? `<div class="compare-toolbar"><span class="micro-label">Motion Clips</span><div class="compare-toolbar-right">${{annControls}}</div></div>` : ''}}
            <div class="side-grid" data-media-box="1" data-media-kind="side" data-media-w="${{esc(vSize[0] || '')}}" data-media-h="${{esc(vSize[1] || '')}}">
              <div class="media-frame">
                <div class="media-frame-label">Before Clip</div>
                ${{d.before.video_rel ? `<div class="media-img-wrap"><video src="${{esc(d.before.video_rel)}}" controls loop playsinline webkit-playsinline muted preload="metadata"></video>${{vidB ? `<div class="ann-layer">${{vidB}}</div>` : ''}}</div>` : '<div class="muted">No clip</div>'}}
              </div>
              <div class="media-frame">
                <div class="media-frame-label">After Clip</div>
                ${{d.after.video_rel ? `<div class="media-img-wrap"><video src="${{esc(d.after.video_rel)}}" controls loop playsinline webkit-playsinline muted preload="metadata"></video>${{vidA ? `<div class="ann-layer">${{vidA}}</div>` : ''}}</div>` : '<div class="muted">No clip</div>'}}
              </div>
            </div>
            ${{renderAnnotationLegendHtml(anns)}}
          </div>
        `;
      }}
    }}

    const hasMotionVideo = Boolean(
      d.category === 'motion' && (d.compare_video_rel || d.before.video_rel || d.after.video_rel)
    );
    const imgHtml = (!hasMotionVideo && (d.before.frame_rel || d.after.frame_rel))
      ? renderImageComparisonHtml(
          cmpKey,
          d.before.frame_rel,
          d.after.frame_rel,
          'Before',
          'After',
          anns,
          d.before.frame_size,
          d.after.frame_size
        )
      : '';

    const cleanLegacyVisualText = (raw) => {{
      let s = String(raw || '').trim();
      if (!s) return '';
      s = s.replace(/^Verified\\s+PASS(?:\\s+in\\s+run-\\d+)?(?:\\s+frame_\\d+(?:\\.png)?)?\\s*:\\s*/i, '');
      const dtMap = {{
        XXXL: 'Extra Extra Extra Large',
        XXL: 'Extra Extra Large',
        XL: 'Extra Large',
        L: 'Large',
        M: 'Medium'
      }};
      s = s.replace(/\\b(?:UICTContentSizeCategory)?Accessibility(XXXL|XXL|XL|L|M)\\b/g, (_m, code) => `Accessibility ${{dtMap[code] || code}}`);
      return s.trim();
    }};

    const rawWhatChanged = Array.isArray(d.what_changed)
      ? d.what_changed.map(item => String(item || '').trim()).filter(Boolean)
      : [];
    let narrativeHtml = '';
    if (rawWhatChanged.length > 0) {{
      narrativeHtml = `
        <div class="what-changed-block">
          <div class="micro-label">What Changed</div>
          <ul class="what-changed-list">${{rawWhatChanged.map(item => `<li>${{esc(item)}}</li>`).join('')}}</ul>
        </div>
      `;
    }} else if (d.status === 'fixed') {{
      const fallbackBullets = [];
      const cleanedAfter = cleanLegacyVisualText(d.after && d.after.note);
      const cleanedBefore = cleanLegacyVisualText(d.before && d.before.note);
      if (cleanedAfter) fallbackBullets.push(cleanedAfter);
      else if (cleanedBefore) fallbackBullets.push(cleanedBefore);
      else fallbackBullets.push('Visual issue resolved and verified in the updated capture.');
      narrativeHtml = `
        <div class="what-changed-block">
          <div class="micro-label">What Changed</div>
          <ul class="what-changed-list">${{fallbackBullets.map(item => `<li>${{esc(item)}}</li>`).join('')}}</ul>
        </div>
      `;
    }} else {{
      const observed = cleanLegacyVisualText(d.before && d.before.note) || 'Visual issue observed prior to fix.';
      narrativeHtml = `
        <div class="what-changed-block">
          <div class="micro-label">Observed Issue</div>
          <div class="observed-issue-copy">${{esc(observed)}}</div>
        </div>
      `;
    }}

    const hasFixSummary = Boolean(d.fix_summary && String(d.fix_summary).trim());
    const changedFiles = Array.isArray(d.changed_files) ? d.changed_files.filter(Boolean) : [];
    const implHtml = (hasFixSummary || changedFiles.length > 0)
      ? `<details class="impl-details changed-files"><summary>Implementation Details${{changedFiles.length > 0 ? ` &middot; ${{changedFiles.length}} ${{changedFiles.length === 1 ? 'file' : 'files'}}` : ''}}</summary><div class="impl-details-body">${{hasFixSummary ? `<div class="fix-summary"><strong>Technical Change:</strong> ${{esc(d.fix_summary)}}</div>` : ''}}${{changedFiles.length > 0 ? `<div><strong>Changed Files:</strong><ul class="mono changed-files-list">${{changedFiles.map(f => `<li>${{esc(f)}}</li>`).join('')}}</ul></div>` : ''}}</div></details>`
      : '';

    return `
      <article class="defect-entry" id="card-${{esc(d.path_id)}}-${{esc(d.defect_id)}}">
        <div class="defect-header">
          <div class="defect-header-main">
            <h3>${{esc(cleanLegacyVisualText(d.title))}}</h3>
            <div class="meta-row" style="margin-top:4px;">
              <span class="status-pill"><span class="status-dot ${{esc(d.status)}}"></span>${{esc(statusLabel(d.status))}}</span>
              <span class="meta-sep">&middot;</span>
              <span>${{esc(catLabel)}}</span>
              <span class="meta-sep">&middot;</span>
              <span>${{esc(d.severity || 'medium')}} severity</span>
              ${{d.scene_screen ? `<span class="meta-sep">&middot;</span><span class="mono">${{esc(d.scene_screen)}}</span>` : ''}}
              ${{(showRoundJump && d.round_id && d.round_label) ? `<span class="meta-sep">&middot;</span><button class="round-badge-btn" type="button" data-jump-round="${{esc(d.round_id)}}" data-jump-defect-card="${{esc(d.path_id)}}-${{esc(d.defect_id)}}">${{esc(d.round_label)}}</button>` : ''}}
              ${{showPathJump ? `<span class="meta-sep">&middot;</span><span>${{esc(d.path_title || d.path_id)}}</span>` : ''}}
            </div>
          </div>
          ${{showPathJump ? `<div class="defect-header-aside"><button class="ghost-link" type="button" data-jump-path="${{esc(d.path_id)}}" data-jump-defect="${{esc(d.defect_id)}}">View in Path &rarr;</button></div>` : ''}}
        </div>
        ${{motionHtml}}
        ${{imgHtml}}
        ${{narrativeHtml}}
        ${{implHtml}}
      </article>
    `;
  }}

  function wireInteractiveControls(root) {{
    root.querySelectorAll('[data-cmp-key]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        const key = btn.getAttribute('data-cmp-key');
        const mode = btn.getAttribute('data-cmp-mode');
        state.compareModes[key] = mode;
        renderReviewStage();
      }});
    }});

    while (activeWipeObservers.length > 0) {{
      const obs = activeWipeObservers.pop();
      try {{ obs.disconnect(); }} catch (_err) {{}}
    }}

    root.querySelectorAll('[data-wipe-input]').forEach(input => {{
      const key = input.getAttribute('data-wipe-input');
      const stage = root.querySelector(`[data-wipe-stage="${{key}}"]`);
      if (!stage) return;
      const overlay = stage.querySelector('.wipe-overlay');
      const divider = stage.querySelector('.wipe-divider');
      const baseImg = stage.querySelector('img.base-img');
      const overlayImg = overlay ? overlay.querySelector('img') : null;
      const overlayAnn = overlay ? overlay.querySelector('.ann-wipe-overlay-layer') : null;
      const syncWidth = () => {{
        if (stage.clientWidth > 0) {{
          const wPx = stage.clientWidth + 'px';
          if (overlayImg) overlayImg.style.width = wPx;
          if (overlayAnn) overlayAnn.style.width = wPx;
        }}
      }};
      const applyPct = (pctVal) => {{
        const clamped = Math.max(0, Math.min(100, Number(pctVal) || 0));
        const rounded = Math.round(clamped * 10) / 10;
        input.value = String(Math.round(rounded));
        const pct = rounded + '%';
        if (overlay) overlay.style.width = pct;
        if (divider) divider.style.left = pct;
        syncWidth();
      }};

      syncWidth();
      requestAnimationFrame(syncWidth);
      if (baseImg) baseImg.addEventListener('load', syncWidth);
      if (overlayImg) overlayImg.addEventListener('load', syncWidth);
      if (typeof ResizeObserver !== 'undefined') {{
        const ro = new ResizeObserver(syncWidth);
        ro.observe(stage);
        activeWipeObservers.push(ro);
      }}

      input.addEventListener('input', () => {{
        applyPct(input.value);
      }});

      let dragStartX = 0;
      let dragStartY = 0;
      let tracking = false;
      let dragging = false;
      let suppressNextClick = false;
      const pctFromClientX = (clientX) => {{
        const rect = stage.getBoundingClientRect();
        if (!rect.width) return 50;
        return ((clientX - rect.left) / rect.width) * 100;
      }};
      stage.addEventListener('dragstart', (e) => {{
        e.preventDefault();
      }});
      stage.addEventListener('pointerdown', (e) => {{
        if (e.button !== 0 && e.pointerType === 'mouse') return;
        const onDivider = Boolean(e.target && e.target.closest && e.target.closest('.wipe-divider'));
        if (onDivider) {{
          e.preventDefault();
          tracking = true;
          dragging = true;
          suppressNextClick = true;
          dragStartX = e.clientX;
          dragStartY = e.clientY;
          stage.classList.add('is-scrubbing');
          try {{ stage.setPointerCapture(e.pointerId); }} catch (_err) {{}}
          applyPct(pctFromClientX(e.clientX));
          return;
        }}
        if (e.pointerType === 'mouse') e.preventDefault();
        tracking = true;
        dragging = false;
        dragStartX = e.clientX;
        dragStartY = e.clientY;
      }});
      stage.addEventListener('pointermove', (e) => {{
        if (!tracking) return;
        const dx = e.clientX - dragStartX;
        const dy = e.clientY - dragStartY;
        if (!dragging) {{
          if (Math.abs(dx) < 6 && Math.abs(dy) < 6) return;
          if (Math.abs(dy) > Math.abs(dx)) {{
            tracking = false;
            return;
          }}
          dragging = true;
          suppressNextClick = true;
          stage.classList.add('is-scrubbing');
          try {{ stage.setPointerCapture(e.pointerId); }} catch (_err) {{}}
        }}
        if (dragging) {{
          applyPct(pctFromClientX(e.clientX));
        }}
      }});
      const endDrag = (e) => {{
        if (!tracking) return;
        if (dragging) {{
          applyPct(pctFromClientX(e.clientX));
          try {{ stage.releasePointerCapture(e.pointerId); }} catch (_err) {{}}
        }}
        stage.classList.remove('is-scrubbing');
        tracking = false;
        dragging = false;
      }};
      stage.addEventListener('pointerup', endDrag);
      stage.addEventListener('pointercancel', endDrag);
      stage.addEventListener('click', (e) => {{
        const onDivider = Boolean(e.target && e.target.closest && e.target.closest('.wipe-divider'));
        if (suppressNextClick || onDivider) {{
          suppressNextClick = false;
          e.preventDefault();
          e.stopPropagation();
          return;
        }}
        const pct = pctFromClientX(e.clientX);
        const curSplit = parseFloat(input.value || '50');
        const chooseBefore = pct <= curSplit;
        const src = stage.getAttribute(chooseBefore ? 'data-before-src' : 'data-after-src');
        const label = stage.getAttribute(chooseBefore ? 'data-before-label' : 'data-after-label');
        const annKey = stage.getAttribute('data-ann-key');
        const anns = (annKey && window.__annRegistry && window.__annRegistry[annKey]) || [];
        openZoom(src, anns, chooseBefore ? 'before' : 'after', label, annKey, {{
          sourceEl: stage,
          pair: {{
            beforeSrc: stage.getAttribute('data-before-src'),
            afterSrc: stage.getAttribute('data-after-src'),
            beforeLabel: stage.getAttribute('data-before-label') || 'Before',
            afterLabel: stage.getAttribute('data-after-label') || 'After',
          }},
        }});
      }});
    }});

    root.querySelectorAll('[data-zoom-src]').forEach(img => {{
      img.addEventListener('click', () => {{
        const src = img.getAttribute('data-zoom-src');
        const annKey = img.getAttribute('data-ann-key');
        const annSide = img.getAttribute('data-ann-side') || 'both';
        const anns = (annKey && window.__annRegistry && window.__annRegistry[annKey]) || [];
        const pBefore = img.getAttribute('data-pair-before');
        const pAfter = img.getAttribute('data-pair-after');
        const pair = (pBefore && pAfter) ? {{
          beforeSrc: pBefore,
          afterSrc: pAfter,
          beforeLabel: img.getAttribute('data-pair-before-label') || 'Before',
          afterLabel: img.getAttribute('data-pair-after-label') || 'After',
        }} : null;
        openZoom(src, anns, annSide, img.getAttribute('alt') || '', annKey, {{
          sourceEl: img,
          pair,
        }});
      }});
    }});

    root.querySelectorAll('[data-toggle-ann]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        const sec = btn.closest('[data-ann-scope]');
        const scopeKey = btn.getAttribute('data-ann-scope') || (sec && sec.getAttribute('data-ann-scope')) || '__default__';
        toggleAnnotationSource(scopeKey, btn.getAttribute('data-toggle-ann'));
      }});
    }});

    root.querySelectorAll('.compare-section').forEach(section => {{
      const chips = section.querySelectorAll('[data-ann-chip-idx]');
      const boxes = section.querySelectorAll('[data-ann-idx]');
      if (chips.length === 0 || boxes.length === 0) return;
      const setHighlight = (targetIdx) => {{
        boxes.forEach(b => {{
          const active = targetIdx !== null && b.getAttribute('data-ann-idx') === targetIdx;
          b.classList.toggle('highlighted', active);
          b.classList.toggle('dimmed', targetIdx !== null && !active);
        }});
        chips.forEach(c => {{
          const active = targetIdx !== null && c.getAttribute('data-ann-chip-idx') === targetIdx;
          c.classList.toggle('highlighted', active);
        }});
      }};
      chips.forEach(chip => {{
        const idx = chip.getAttribute('data-ann-chip-idx');
        chip.addEventListener('mouseenter', () => setHighlight(idx));
        chip.addEventListener('mouseleave', () => setHighlight(null));
        chip.addEventListener('click', () => {{
          const already = chip.classList.contains('highlighted');
          setHighlight(already ? null : idx);
        }});
      }});
    }});

    root.querySelectorAll('[data-vid-toggle]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        const vid = document.getElementById(btn.getAttribute('data-vid-toggle'));
        if (!vid) return;
        if (vid.paused) vid.play();
        else vid.pause();
      }});
    }});

    root.querySelectorAll('[data-vid-speed]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        const vidId = btn.getAttribute('data-vid-speed');
        const rate = parseFloat(btn.getAttribute('data-rate') || '1');
        const vid = document.getElementById(vidId);
        if (vid) vid.playbackRate = rate;
        root.querySelectorAll(`[data-vid-speed="${{vidId}}"]`).forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
      }});
    }});

    root.querySelectorAll('[data-jump-path]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        const pid = btn.getAttribute('data-jump-path');
        const did = btn.getAttribute('data-jump-defect');
        state.selectedPathId = pid;
        state.mode = 'exploration_path';
        if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
        renderApp();
        const target = document.getElementById(`card-${{pid}}-${{did}}`);
        if (target) target.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
      }});
    }});

    root.querySelectorAll('[data-jump-round]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        const rid = btn.getAttribute('data-jump-round');
        const cardSuffix = btn.getAttribute('data-jump-defect-card');
        const targetRound = (MODEL.rounds || []).find(r => r.round_id === rid);
        if (!targetRound) return;
        if (state.roundFilter === 'refined' && !targetRound.refined) {{
          state.roundFilter = 'all';
        }}
        state.selectedRoundId = rid;
        if (targetRound.primary_path_id) state.selectedPathId = targetRound.primary_path_id;
        state.mode = 'round';
        if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
        renderApp();
        if (cardSuffix) {{
          const target = document.getElementById(`card-${{cardSuffix}}`);
          if (target) target.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
        }}
      }});
    }});
  }}

  function scrollActiveSidebarItemIntoView() {{
    let containerId = 'path-sidebar';
    if (state.mode === 'round') containerId = 'round-sidebar';
    else if (state.mode === 'all_issues') containerId = 'issues-nav-list';
    const container = document.getElementById(containerId);
    if (!container) return;
    const activeBtn = container.querySelector('.path-item.active');
    if (activeBtn && typeof activeBtn.scrollIntoView === 'function') {{
      activeBtn.scrollIntoView({{ block: 'nearest' }});
    }}
  }}

  function stepNavigation(delta) {{
    if (state.mode === 'round') {{
      const list = visibleRounds();
      if (list.length === 0) return;
      const curIdx = Math.max(0, list.findIndex(r => r.round_id === state.selectedRoundId));
      const nextIdx = Math.max(0, Math.min(list.length - 1, curIdx + delta));
      if (nextIdx === curIdx && list[curIdx].round_id === state.selectedRoundId) return;
      state.selectedRoundId = list[nextIdx].round_id;
      if (list[nextIdx].primary_path_id) state.selectedPathId = list[nextIdx].primary_path_id;
    }} else if (state.mode === 'exploration_path') {{
      const paths = MODEL.paths || [];
      if (paths.length === 0) return;
      const curIdx = Math.max(0, paths.findIndex(p => p.path_id === state.selectedPathId));
      const nextIdx = Math.max(0, Math.min(paths.length - 1, curIdx + delta));
      if (nextIdx === curIdx && paths[curIdx].path_id === state.selectedPathId) return;
      state.selectedPathId = paths[nextIdx].path_id;
    }} else {{
      const list = filteredDefects();
      if (list.length === 0) return;
      const curIdx = Math.max(0, list.findIndex(d => issueKeyOf(d) === state.selectedIssueKey));
      const nextIdx = Math.max(0, Math.min(list.length - 1, curIdx + delta));
      if (nextIdx === curIdx && issueKeyOf(list[curIdx]) === state.selectedIssueKey) return;
      state.selectedIssueKey = issueKeyOf(list[nextIdx]);
    }}
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollActiveSidebarItemIntoView();
    scrollReviewToTop();
  }}

  function renderSidebarLists() {{
    const allRounds = MODEL.rounds || [];
    const refinedTotal = allRounds.filter(r => r.refined).length;
    const chipRefined = document.getElementById('round-filter-refined');
    const chipAll = document.getElementById('round-filter-all');
    if (chipRefined) {{
      chipRefined.textContent = `Refined (${{refinedTotal}})`;
      chipRefined.classList.toggle('active', state.roundFilter === 'refined');
    }}
    if (chipAll) {{
      chipAll.textContent = `All (${{allRounds.length}})`;
      chipAll.classList.toggle('active', state.roundFilter === 'all');
    }}

    const roundsVis = visibleRounds();
    const roundEl = document.getElementById('round-sidebar');
    if (roundEl) {{
      if (allRounds.length === 0) {{
        roundEl.innerHTML = '<div class="muted" style="padding:8px;">No rounds recorded yet.</div>';
      }} else if (roundsVis.length === 0) {{
        roundEl.innerHTML = `
          <div class="muted" style="padding:8px; display:flex; flex-direction:column; gap:8px;">
            <span>No rounds recorded defect fixes.</span>
            <button id="show-all-rounds-btn" class="btn" type="button">Show All Rounds (${{allRounds.length}})</button>
          </div>
        `;
        const showAllBtn = document.getElementById('show-all-rounds-btn');
        if (showAllBtn) {{
          showAllBtn.addEventListener('click', () => {{
            state.roundFilter = 'all';
            renderApp();
          }});
        }}
      }} else {{
        if (!roundsVis.some(r => r.round_id === state.selectedRoundId)) {{
          state.selectedRoundId = roundsVis[0].round_id;
        }}
        const pathById = Object.fromEntries((MODEL.paths || []).map(p => [p.path_id, p]));
        roundEl.innerHTML = roundsVis.map(r => {{
          const isAct = r.round_id === state.selectedRoundId;
          const pObj = r.primary_path_id ? pathById[r.primary_path_id] : null;
          const pathSubtitle = pObj ? pObj.title : ((r.path_ids && r.path_ids.length > 0) ? r.path_ids.join(', ') : 'Audit pass');
          const metaParts = [];
          if (r.wave != null) metaParts.push(`Wave ${{r.wave}}`);
          if (r.defects_total > 0) metaParts.push(`${{r.defects_fixed}}/${{r.defects_total}} fixed`);
          else metaParts.push('Clean pass');
          const durTxt = formatDurationSec(r.duration_sec);
          if (durTxt) metaParts.push(durTxt);
          const dotStatus = r.defects_total > 0 ? (r.defects_fixed === r.defects_total ? 'passed' : 'in_progress') : r.status;
          return `
            <button class="path-item ${{isAct ? 'active' : ''}}" type="button" data-select-round="${{esc(r.round_id)}}">
              <div class="path-item-title">
                <span>${{esc(r.label)}}</span>
                <span class="status-dot ${{esc(dotStatus)}}"></span>
              </div>
              <div class="path-item-meta" style="color:var(--ink-secondary);">${{esc(pathSubtitle)}}</div>
              <div class="path-item-meta">${{metaParts.map(esc).join(' &middot; ')}}</div>
            </button>
          `;
        }}).join('');
        roundEl.querySelectorAll('[data-select-round]').forEach(btn => {{
          btn.addEventListener('click', () => {{
            const rid = btn.getAttribute('data-select-round');
            state.selectedRoundId = rid;
            const rObj = roundsVis.find(item => item.round_id === rid);
            if (rObj && rObj.primary_path_id) state.selectedPathId = rObj.primary_path_id;
            closeDrawer();
            if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
            renderApp();
            scrollReviewToTop();
          }});
        }});
      }}
    }}
    const paths = MODEL.paths || [];
    const pathEl = document.getElementById('path-sidebar');
    if (paths.length === 0) {{
      pathEl.innerHTML = '<div class="muted" style="padding:8px;">No exploration paths recorded yet.</div>';
    }} else {{
      pathEl.innerHTML = paths.map(p => {{
        const fixedCnt = (p.defects || []).filter(d => d.status === 'fixed').length;
        const totalCnt = (p.defects || []).length;
        const isAct = p.path_id === state.selectedPathId;
        return `
          <button class="path-item ${{isAct ? 'active' : ''}}" type="button" data-select-path="${{esc(p.path_id)}}">
            <div class="path-item-title">
              <span>${{esc(p.title)}}</span>
              <span class="status-dot ${{esc(p.status)}}"></span>
            </div>
            <div class="path-item-meta">${{esc(p.priority)}} &middot; ${{fixedCnt}}/${{totalCnt}} fixed &middot; ${{(p.steps || []).length}} steps</div>
          </button>
        `;
      }}).join('');
      pathEl.querySelectorAll('[data-select-path]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          state.selectedPathId = btn.getAttribute('data-select-path');
          closeDrawer();
          if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
          renderApp();
          scrollReviewToTop();
        }});
      }});
    }}

    const issues = filteredDefects();
    const issueNavEl = document.getElementById('issues-nav-list');
    if (issues.length === 0) {{
      issueNavEl.innerHTML = '<div class="muted" style="padding:8px;">No issues match the current filters.</div>';
    }} else {{
      if (!issues.some(d => issueKeyOf(d) === state.selectedIssueKey)) {{
        state.selectedIssueKey = issueKeyOf(issues[0]);
      }}
      issueNavEl.innerHTML = issues.map(d => {{
        const k = issueKeyOf(d);
        const isAct = k === state.selectedIssueKey;
        const cat = d.category === 'motion' ? 'Motion' : 'Static';
        return `
          <button class="path-item ${{isAct ? 'active' : ''}}" type="button" data-select-issue="${{esc(k)}}">
            <div class="path-item-title">
              <span>${{esc(d.title)}}</span>
              <span class="status-dot ${{esc(d.status)}}"></span>
            </div>
            <div class="path-item-meta">${{esc(cat)}} &middot; ${{esc(d.severity || 'medium')}} &middot; ${{esc(d.path_title)}}</div>
          </button>
        `;
      }}).join('');
      issueNavEl.querySelectorAll('[data-select-issue]').forEach(btn => {{
        btn.addEventListener('click', () => {{
          state.selectedIssueKey = btn.getAttribute('data-select-issue');
          closeDrawer();
          if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
          renderApp();
          scrollReviewToTop();
        }});
      }});
    }}
  }}

  function activeStepsContext() {{
    const paths = MODEL.paths || [];
    if (state.mode === 'round') {{
      const roundsVis = visibleRounds();
      const activeRound = roundsVis.find(r => r.round_id === state.selectedRoundId) || roundsVis[0] || null;
      if (!activeRound) return {{ path: null, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: false }};
      const p = paths.find(item => item.path_id === activeRound.primary_path_id) || null;
      const keySet = new Set(activeRound.defect_keys || []);
      const hiSet = new Set();
      if (p) {{
        (p.defects || []).forEach(d => {{
          if (keySet.has(issueKeyOf(d)) && d.step_index != null) {{
            hiSet.add(Number(d.step_index));
          }}
        }});
      }}
      return {{ path: p, highlightStep: null, highlightSteps: hiSet, fromIssuesMode: false }};
    }}
    if (state.mode === 'exploration_path') {{
      const p = paths.find(item => item.path_id === state.selectedPathId) || paths[0] || null;
      return {{ path: p, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: false }};
    }}
    const issues = filteredDefects();
    const activeDefect = issues.find(d => issueKeyOf(d) === state.selectedIssueKey) || issues[0] || null;
    if (!activeDefect) return {{ path: null, highlightStep: null, highlightSteps: new Set(), fromIssuesMode: true }};
    const parentPath = paths.find(item => item.path_id === activeDefect.path_id) || null;
    const hi = activeDefect.step_index != null ? Number(activeDefect.step_index) : null;
    return {{ path: parentPath, highlightStep: hi, highlightSteps: hi !== null ? new Set([hi]) : new Set(), fromIssuesMode: true }};
  }}

  function renderStepsPanel() {{
    const subEl = document.getElementById('steps-panel-subtitle');
    const bodyEl = document.getElementById('steps-panel-body');
    if (!bodyEl) return;
    const ctx = activeStepsContext();
    const p = ctx.path;
    if (subEl) {{
      if (!p) subEl.textContent = 'No active path';
      else if (ctx.fromIssuesMode) subEl.textContent = `Path: ${{p.title}}`;
      else {{
        const prefix = p.direct_entry ? 'Direct Entry · ' : '';
        subEl.textContent = `${{prefix}}${{(p.steps || []).length}} steps · Entry: ${{p.entry_screen || MODEL.root_screen || 'root'}}`;
      }}
    }}
    if (!p || !(p.steps || []).length) {{
      bodyEl.innerHTML = '<div class="muted">No exploration steps recorded.</div>';
      updateStepsControlsUi();
      return;
    }}
    const listHtml = p.steps.map((st, idx) => {{
      const stepNum = st.step_index != null ? Number(st.step_index) : (idx + 1);
      const isHighlight = (ctx.highlightStep !== null && stepNum === ctx.highlightStep) || Boolean(ctx.highlightSteps && ctx.highlightSteps.has(stepNum));
      const routeParts = [];
      if (st.from_screen) routeParts.push(st.from_screen);
      if (st.to_screen) routeParts.push(st.to_screen);
      return `
        <li class="step-card ${{isHighlight ? 'active' : ''}}" data-step-index="${{stepNum}}">
          <div class="step-card-top">
            <div class="step-card-title">
              <span class="step-num">${{stepNum}}</span>
              <span>${{esc(st.action || 'Step')}}</span>
            </div>
            ${{isHighlight ? '<span class="step-issue-tag">Issue Step</span>' : ''}}
          </div>
          ${{routeParts.length ? `<div class="step-card-sub mono">${{esc(routeParts.join(' -> '))}}</div>` : ''}}
          ${{st.accessibility_target ? `<div class="step-card-sub mono">${{esc(st.accessibility_target)}}</div>` : ''}}
          ${{st.expected_outcome ? `<div class="step-card-sub">${{esc(st.expected_outcome)}}</div>` : ''}}
        </li>
      `;
    }}).join('');
    bodyEl.innerHTML = `<ol class="steps-panel-list">${{listHtml}}</ol>`;
    updateStepsControlsUi();
  }}

  function renderStageTopbarAndDock(idx, total, label) {{
    const topEl = document.getElementById('stage-topbar');
    const canPrev = total > 0 && idx > 0;
    const canNext = total > 0 && idx < total - 1;
    topEl.innerHTML = `
      <div class="meta-row">
        <span style="font-weight:600; color:var(--ink);">${{esc(label)}}</span>
        <span class="meta-sep">&middot;</span>
        <span>${{total > 0 ? `${{idx + 1}} of ${{total}}` : '0 items'}}</span>
      </div>
      <div class="stage-topbar-actions">
        <button class="btn" type="button" id="top-prev-btn" ${{canPrev ? '' : 'disabled'}}>&larr; Prev</button>
        <button class="btn" type="button" id="top-next-btn" ${{canNext ? '' : 'disabled'}}>Next &rarr;</button>
        <button class="btn" type="button" id="top-steps-btn">Steps</button>
        <button class="btn" type="button" id="top-map-btn">Map</button>
      </div>
    `;
    document.getElementById('top-prev-btn').addEventListener('click', () => stepNavigation(-1));
    document.getElementById('top-next-btn').addEventListener('click', () => stepNavigation(1));
    document.getElementById('top-steps-btn').addEventListener('click', toggleDesktopSteps);
    document.getElementById('top-map-btn').addEventListener('click', () => {{
      if (state.mapMode === 'hidden') setMapMode(isDesktop() ? 'pip' : 'fullscreen');
      else if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
      else setMapMode('hidden');
    }});
    updateTopMapButtonLabel();
    updateStepsControlsUi();

    const dockPrev = document.getElementById('dock-prev');
    const dockNext = document.getElementById('dock-next');
    const dockText = document.getElementById('dock-picker-text');
    dockPrev.disabled = !canPrev;
    dockNext.disabled = !canNext;
    dockText.textContent = total > 0 ? `${{idx + 1}}/${{total}} \u00b7 ${{label}}` : label;
  }}

  function renderReviewStage() {{
    const contentEl = document.getElementById('stage-review-content');
    if (state.mode === 'round') {{
      const roundsVis = visibleRounds();
      if (roundsVis.length === 0) {{
        renderStageTopbarAndDock(0, 0, 'No Matching Rounds');
        contentEl.innerHTML = `
          <div class="empty-state">
            <div>No rounds match the current filter.</div>
            <button id="stage-show-all-rounds" class="btn" type="button">Show All Rounds</button>
          </div>
        `;
        const btnAll = document.getElementById('stage-show-all-rounds');
        if (btnAll) {{
          btnAll.addEventListener('click', () => {{
            state.roundFilter = 'all';
            renderApp();
          }});
        }}
        renderStepsPanel();
        return;
      }}
      let curIdx = roundsVis.findIndex(r => r.round_id === state.selectedRoundId);
      if (curIdx < 0) {{
        curIdx = 0;
        state.selectedRoundId = roundsVis[0].round_id;
      }}
      const r = roundsVis[curIdx];
      const paths = MODEL.paths || [];
      const p = r.primary_path_id ? paths.find(item => item.path_id === r.primary_path_id) : null;
      if (p) state.selectedPathId = p.path_id;
      const topLabel = p ? `${{r.label}} \u00b7 ${{p.title}}` : r.label;
      renderStageTopbarAndDock(curIdx, roundsVis.length, topLabel);

      let entranceSectionHtml = '';
      if (p) {{
        const baseFrame = p.baseline ? p.baseline.frame_rel : null;
        const finFrame = p.final ? p.final.frame_rel : null;
        const baseSize = p.baseline ? p.baseline.frame_size : null;
        const finSize = p.final ? p.final.frame_size : null;
        if (p.entrance_changed && baseFrame && finFrame) {{
          entranceSectionHtml = `
            <div>
              <div class="section-heading">Entrance Overview</div>
              ${{renderImageComparisonHtml(`overview-${{p.path_id}}`, baseFrame, finFrame, 'Entrance Before (Baseline)', 'Entrance After (Final)', p.entrance_annotations || [], baseSize, finSize)}}
            </div>
          `;
        }} else if (finFrame || baseFrame) {{
          entranceSectionHtml = `
            <div>
              <div class="section-heading">Entrance Overview</div>
              ${{renderSingleEntranceHtml(`overview-${{p.path_id}}`, finFrame || baseFrame, finFrame ? finSize : baseSize)}}
            </div>
          `;
        }}
      }}

      const keySet = new Set(r.defect_keys || []);
      const roundDefects = allDefectsFlat().filter(d => keySet.has(issueKeyOf(d)) || d.round_id === r.round_id);
      const multiPathRound = (r.path_ids || []).length > 1;
      const defectsHtml = roundDefects.length > 0
        ? roundDefects.map(d => renderDefectCardHtml(d, multiPathRound, false)).join('')
        : `<div class="round-clean-pass"><strong>Clean Audit Pass</strong> &mdash; No visual or interaction defects required fixes in ${{esc(r.label)}}${{p ? ` on ${{esc(p.title)}}` : ''}}.</div>`;

      const durTxt = formatDurationSec(r.duration_sec);
      const commitShort = r.commit ? String(r.commit).slice(0, 7) : '';
      const dotCls = roundDefects.length > 0
        ? (r.defects_fixed === roundDefects.length ? 'passed' : 'in_progress')
        : r.status;

      contentEl.innerHTML = `
        <div class="detail-panel">
          <div class="path-detail-header">
            <h2>${{esc(p ? `${{r.label}}: ${{p.title}}` : r.label)}}</h2>
            <div class="meta-row">
              <span class="status-pill"><span class="status-dot ${{esc(dotCls)}}"></span>${{esc(statusLabel(r.status))}}</span>
              ${{r.wave != null ? `<span class="meta-sep">&middot;</span><span>Wave ${{esc(r.wave)}}</span>` : ''}}
              ${{commitShort ? `<span class="meta-sep">&middot;</span><span class="mono">commit ${{esc(commitShort)}}</span>` : ''}}
              ${{durTxt ? `<span class="meta-sep">&middot;</span><span>${{esc(durTxt)}}</span>` : ''}}
              ${{p ? `<span class="meta-sep">&middot;</span><span>${{esc(p.priority)}}</span><span class="meta-sep">&middot;</span><span class="mono">${{esc(p.path_id)}}</span><span class="meta-sep">&middot;</span><span>Entry: <span class="mono">${{esc(p.entry_screen || MODEL.root_screen || 'root')}}</span></span>` : ''}}
              ${{(p && p.focus_screen && p.focus_screen !== p.entry_screen) ? `<span class="meta-sep">&middot;</span><span>Scene: <span class="mono">${{esc(p.focus_screen)}}</span></span>` : ''}}
              ${{(p && p.direct_entry) ? `<span class="meta-sep">&middot;</span><span class="status-pill">Direct Entry</span>` : ''}}
            </div>
          </div>

          ${{entranceSectionHtml}}

          <div>
            <div class="section-heading">Fixed Issues (${{roundDefects.length}})</div>
            <div class="issues-list">${{defectsHtml}}</div>
          </div>
        </div>
      `;
      wireInteractiveControls(contentEl);
      renderStepsPanel();
      applyPhysicalMediaBounds();
    }} else if (state.mode === 'exploration_path') {{
      const paths = MODEL.paths || [];
      const curIdx = paths.findIndex(p => p.path_id === state.selectedPathId);
      const p = curIdx >= 0 ? paths[curIdx] : paths[0];
      if (!p) {{
        renderStageTopbarAndDock(0, 0, 'No Exploration Paths');
        contentEl.innerHTML = '<div class="empty-state">No exploration paths recorded yet.</div>';
        renderStepsPanel();
        return;
      }}
      state.selectedPathId = p.path_id;
      renderStageTopbarAndDock(Math.max(0, curIdx), paths.length, p.title);

      const baseFrame = p.baseline ? p.baseline.frame_rel : null;
      const finFrame = p.final ? p.final.frame_rel : null;
      const baseSize = p.baseline ? p.baseline.frame_size : null;
      const finSize = p.final ? p.final.frame_size : null;
      let entranceSectionHtml = '';
      if (p.entrance_changed && baseFrame && finFrame) {{
        entranceSectionHtml = `
          <div>
            <div class="section-heading">Entrance Overview</div>
            ${{renderImageComparisonHtml(`overview-${{p.path_id}}`, baseFrame, finFrame, 'Entrance Before (Baseline)', 'Entrance After (Final)', p.entrance_annotations || [], baseSize, finSize)}}
          </div>
        `;
      }} else if (finFrame || baseFrame) {{
        entranceSectionHtml = `
          <div>
            <div class="section-heading">Entrance Overview</div>
            ${{renderSingleEntranceHtml(`overview-${{p.path_id}}`, finFrame || baseFrame, finFrame ? finSize : baseSize)}}
          </div>
        `;
      }}

      const defectsHtml = (p.defects || []).length > 0
        ? p.defects.map(d => renderDefectCardHtml({{ ...d, path_title: p.title }}, false)).join('')
        : '<div class="muted">No defects found on this exploration path.</div>';

      contentEl.innerHTML = `
        <div class="detail-panel">
          <div class="path-detail-header">
            <h2>${{esc(p.title)}}</h2>
            <div class="meta-row">
              <span class="status-pill"><span class="status-dot ${{esc(p.status)}}"></span>${{esc(statusLabel(p.status))}}</span>
              <span class="meta-sep">&middot;</span>
              <span>${{esc(p.priority)}}</span>
              <span class="meta-sep">&middot;</span>
              <span class="mono">${{esc(p.path_id)}}</span>
              <span class="meta-sep">&middot;</span>
              <span>Entry: <span class="mono">${{esc(p.entry_screen || MODEL.root_screen || 'root')}}</span></span>
              ${{p.focus_screen && p.focus_screen !== p.entry_screen ? `<span class="meta-sep">&middot;</span><span>Scene: <span class="mono">${{esc(p.focus_screen)}}</span></span>` : ''}}
              ${{p.direct_entry ? `<span class="meta-sep">&middot;</span><span class="status-pill">Direct Entry</span>` : ''}}
            </div>
          </div>

          ${{entranceSectionHtml}}

          <div>
            <div class="section-heading">Fixed Issues (${{(p.defects || []).length}})</div>
            <div class="issues-list">${{defectsHtml}}</div>
          </div>
        </div>
      `;
      wireInteractiveControls(contentEl);
      renderStepsPanel();
      applyPhysicalMediaBounds();
    }} else {{
      const issues = filteredDefects();
      if (issues.length === 0) {{
        renderStageTopbarAndDock(0, 0, 'No Matching Issues');
        contentEl.innerHTML = `
          <div class="empty-state">
            <div>No issues match the current filters.</div>
            <button id="reset-filters-btn" class="btn" type="button">Reset Filters</button>
          </div>
        `;
        const resetBtn = document.getElementById('reset-filters-btn');
        if (resetBtn) {{
          resetBtn.addEventListener('click', () => {{
            document.getElementById('filter-category').value = 'all';
            document.getElementById('filter-status').value = 'all';
            const fRound = document.getElementById('filter-round');
            if (fRound) fRound.value = 'all';
            document.getElementById('filter-path').value = 'all';
            document.getElementById('filter-search').value = '';
            state.selectedIssueKey = null;
            renderApp();
          }});
        }}
        renderStepsPanel();
        return;
      }}
      let curIdx = issues.findIndex(d => issueKeyOf(d) === state.selectedIssueKey);
      if (curIdx < 0) {{
        curIdx = 0;
        state.selectedIssueKey = issueKeyOf(issues[0]);
      }}
      const d = issues[curIdx];
      if (d && d.path_id) state.selectedPathId = d.path_id;
      renderStageTopbarAndDock(curIdx, issues.length, d.title);
      contentEl.innerHTML = `<div class="detail-panel">${{renderDefectCardHtml(d, true)}}</div>`;
      wireInteractiveControls(contentEl);
      renderStepsPanel();
      applyPhysicalMediaBounds();
    }}
  }}

  function syncModeTabs() {{
    const roundBtn = document.getElementById('mode-round-btn');
    const pathBtn = document.getElementById('mode-path-btn');
    const issueBtn = document.getElementById('mode-issues-btn');
    const roundNav = document.getElementById('nav-round-section');
    const pathNav = document.getElementById('nav-path-section');
    const issueNav = document.getElementById('nav-issues-section');
    const isRound = state.mode === 'round';
    const isPath = state.mode === 'exploration_path';
    const isIssue = state.mode === 'all_issues';
    if (roundBtn) {{
      roundBtn.classList.toggle('active', isRound);
      roundBtn.setAttribute('aria-selected', isRound ? 'true' : 'false');
    }}
    pathBtn.classList.toggle('active', isPath);
    pathBtn.setAttribute('aria-selected', isPath ? 'true' : 'false');
    issueBtn.classList.toggle('active', isIssue);
    issueBtn.setAttribute('aria-selected', isIssue ? 'true' : 'false');
    if (roundNav) roundNav.classList.toggle('hidden', !isRound);
    pathNav.classList.toggle('hidden', !isPath);
    issueNav.classList.toggle('hidden', !isIssue);
  }}

  function renderApp() {{
    syncModeTabs();
    renderSidebarLists();
    renderReviewStage();
    if (state.mapMode !== 'hidden') renderExplorationMap();
  }}

  document.getElementById('mode-round-btn').addEventListener('click', () => {{
    state.mode = 'round';
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollReviewToTop();
  }});
  document.getElementById('round-filter-refined').addEventListener('click', () => {{
    state.roundFilter = 'refined';
    renderApp();
    scrollReviewToTop();
  }});
  document.getElementById('round-filter-all').addEventListener('click', () => {{
    state.roundFilter = 'all';
    renderApp();
    scrollReviewToTop();
  }});

  document.getElementById('mode-path-btn').addEventListener('click', () => {{
    state.mode = 'exploration_path';
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollReviewToTop();
  }});
  document.getElementById('mode-issues-btn').addEventListener('click', () => {{
    state.mode = 'all_issues';
    if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    renderApp();
    scrollReviewToTop();
  }});

  document.getElementById('nav-map-btn').addEventListener('click', () => {{
    if (state.mapMode === 'hidden') setMapMode(isDesktop() ? 'pip' : 'fullscreen');
    else if (state.mapMode === 'fullscreen') setMapMode(isDesktop() ? 'pip' : 'hidden');
    else setMapMode('hidden');
  }});
  document.getElementById('map-expand-btn').addEventListener('click', () => setMapMode('fullscreen'));
  document.getElementById('map-pip-btn').addEventListener('click', () => setMapMode('pip'));
  document.getElementById('map-hide-btn').addEventListener('click', () => setMapMode('hidden'));
  document.getElementById('map-zoom-in').addEventListener('click', () => zoomMapBy(1.25));
  document.getElementById('map-zoom-out').addEventListener('click', () => zoomMapBy(1 / 1.25));
  document.getElementById('map-zoom-fit').addEventListener('click', () => fitMapToViewport({{ animated: true }}));
  document.getElementById('map-path-select').addEventListener('change', (e) => {{
    state.selectedPathId = e.target.value;
    renderExplorationMap();
    renderSidebarLists();
  }});
  const mobileLegendBtn = document.getElementById('map-mobile-legend-btn');
  if (mobileLegendBtn) {{
    mobileLegendBtn.addEventListener('click', () => {{
      const pop = document.getElementById('map-mobile-legend-popover');
      if (pop) pop.classList.toggle('hidden');
    }});
  }}
  const sheetCloseBtn = document.getElementById('map-sheet-close');
  if (sheetCloseBtn) {{
    sheetCloseBtn.addEventListener('click', () => {{
      state.mapSelectedScreenId = null;
      state.mapFocusedScreenId = null;
      renderExplorationMap();
    }});
  }}
  const sheetFocusBtn = document.getElementById('map-sheet-focus');
  if (sheetFocusBtn) {{
    sheetFocusBtn.addEventListener('click', () => {{
      if (state.mapSelectedScreenId) focusMapNode(state.mapSelectedScreenId);
    }});
  }}
  const sheetCycleBtn = document.getElementById('map-sheet-cycle');
  if (sheetCycleBtn) {{
    sheetCycleBtn.addEventListener('click', () => {{
      if (!state.mapSelectedScreenId) return;
      selectMobileMapNode(state.mapSelectedScreenId, true);
    }});
  }}
  const sheetOpenBtn = document.getElementById('map-sheet-open');
  if (sheetOpenBtn) {{
    sheetOpenBtn.addEventListener('click', () => {{
      state.mode = 'exploration_path';
      setMapMode('hidden');
      renderApp();
      scrollReviewToTop();
    }});
  }}

  document.getElementById('dock-prev').addEventListener('click', () => stepNavigation(-1));
  document.getElementById('dock-next').addEventListener('click', () => stepNavigation(1));
  document.getElementById('dock-picker').addEventListener('click', () => {{
    if (state.drawerOpen) closeDrawer();
    else openDrawer();
  }});
  document.getElementById('dock-map').addEventListener('click', () => setMapMode('fullscreen'));
  document.getElementById('dock-zoom-in').addEventListener('click', () => zoomMapBy(1.25));
  document.getElementById('dock-zoom-out').addEventListener('click', () => zoomMapBy(1 / 1.25));
  document.getElementById('dock-scale-fit').addEventListener('click', () => fitMapToViewport({{ animated: true }}));
  document.getElementById('dock-map-back').addEventListener('click', () => setMapMode('hidden'));

  const roundSelect = document.getElementById('filter-round');
  if (roundSelect) {{
    (MODEL.rounds || []).forEach(r => {{
      const opt = document.createElement('option');
      opt.value = r.round_id;
      opt.textContent = r.label;
      roundSelect.appendChild(opt);
    }});
  }}
  const pathSelect = document.getElementById('filter-path');
  (MODEL.paths || []).forEach(p => {{
    const opt = document.createElement('option');
    opt.value = p.path_id;
    opt.textContent = p.title;
    pathSelect.appendChild(opt);
  }});
  ['filter-category', 'filter-status', 'filter-round', 'filter-path'].forEach(id => {{
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener('change', () => {{
      state.selectedIssueKey = null;
      renderSidebarLists();
      renderReviewStage();
    }});
  }});
  document.getElementById('filter-search').addEventListener('input', () => {{
    renderSidebarLists();
    renderReviewStage();
  }});

  try {{
    const savedTheme = localStorage.getItem('auto-refine-theme');
    if (savedTheme === 'light' || savedTheme === 'dark') {{
      document.documentElement.setAttribute('data-theme', savedTheme);
      state.theme = savedTheme;
    }}
  }} catch (_e) {{}}
  wireMapViewport();
  wirePipResize();
  wireLightboxViewport();
  wireOverlayScrollContainment();
  renderChromeHeaders();
  syncCalibrationModalUi();
  syncResponsiveStepsLayout();
  if (typeof ResizeObserver === 'function') {{
    const stagePaneEl = document.querySelector('.stage-pane');
    if (stagePaneEl) {{
      const ro = new ResizeObserver(() => {{
        syncResponsiveStepsLayout();
        applyPhysicalMediaBounds();
      }});
      ro.observe(stagePaneEl);
    }}
  }}
  window.addEventListener('resize', () => {{
    syncResponsiveStepsLayout();
    applyPhysicalMediaBounds();
  }});
  setMapMode(state.mapMode, {{ fromPopstate: true }});
  renderApp();
  syncResponsiveStepsLayout();
  applyPhysicalMediaBounds();
  </script>
</body>
</html>
"""


def _write_latest_pointer(pointer_path: str, index_html_path: str) -> str:
    """Write a 100% offline relative HTML redirect at `.auto-refine/latest-report.html`."""
    pointer_abs = os.path.abspath(pointer_path)
    os.makedirs(os.path.dirname(pointer_abs), exist_ok=True)
    rel_target = os.path.relpath(os.path.abspath(index_html_path), os.path.dirname(pointer_abs)).replace(os.sep, "/")
    escaped = html.escape(rel_target)
    content = (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head>\n"
        "<meta charset=\"UTF-8\" />\n"
        f"<meta http-equiv=\"refresh\" content=\"0; url={escaped}\" />\n"
        "<title>Latest Auto-Refine Comparison Report</title>\n"
        "</head>\n"
        "<body>\n"
        f"<p>Redirecting to <a href=\"{escaped}\">{escaped}</a>...</p>\n"
        f"<script>window.location.replace({json.dumps(rel_target)});</script>\n"
        "</body>\n"
        "</html>\n"
    )
    tmp_path = f"{pointer_abs}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp_path, pointer_abs)
    return pointer_abs


def build_report(
    session_dir: str,
    map_path: str | None = None,
    out_dir: str | None = None,
    latest_pointer: str | None = None,
    stitch_videos: bool = True,
    include_raw_instructions: bool = False,
) -> dict[str, Any]:
    """Build self-contained offline Before/After comparison report for `session_dir`."""
    session_abs = os.path.abspath(session_dir)
    resolved_map = os.path.abspath(map_path) if map_path else os.path.join(session_abs, "exploration_map.json")
    if not os.path.isfile(resolved_map):
        raise FileNotFoundError(f"Missing exploration_map.json: {resolved_map}")

    resolved_out = os.path.abspath(out_dir) if out_dir else os.path.join(session_abs, "report")
    os.makedirs(resolved_out, exist_ok=True)
    os.makedirs(os.path.join(resolved_out, "media"), exist_ok=True)

    raw_map = exploration_map.load_map(resolved_map)
    diag = exploration_map.validate_map_data(raw_map)
    if not diag["valid"]:
        raise ValueError(
            "Invalid exploration_map.json (single-root validation failed): " + "; ".join(diag["errors"])
        )
    root_screen = str(diag["root_screen"] or "")
    repo_root = _find_repo_root(session_abs)

    packaged_paths: list[dict[str, Any]] = []
    total_defects = 0
    fixed_defects = 0
    static_defects = 0
    motion_defects = 0
    passed_paths = 0

    for p in raw_map.get("paths", []):
        pid = str(p["path_id"])
        path_media_dir = os.path.join(resolved_out, "media", pid)
        base_pkg = _package_snapshot_media(
            p.get("baseline"),
            path_media_dir,
            "baseline",
            session_abs,
            repo_root,
            resolved_out,
            stitch_videos=stitch_videos,
        )
        fin_pkg = _package_snapshot_media(
            p.get("final"),
            path_media_dir,
            "final",
            session_abs,
            repo_root,
            resolved_out,
            stitch_videos=stitch_videos,
        )
        if p.get("status") == "passed":
            passed_paths += 1

        pkg_defects: list[dict[str, Any]] = []
        for d in p.get("defects", []):
            d_pkg = _package_defect_media(
                d,
                pid,
                session_abs,
                repo_root,
                resolved_out,
                stitch_videos=stitch_videos,
            )
            pkg_defects.append(d_pkg)
            total_defects += 1
            if d_pkg["status"] == "fixed":
                fixed_defects += 1
            if d_pkg["category"] == "motion":
                motion_defects += 1
            else:
                static_defects += 1

        base_file = os.path.join(resolved_out, base_pkg["frame_rel"]) if (base_pkg and base_pkg.get("frame_rel")) else None
        fin_file = os.path.join(resolved_out, fin_pkg["frame_rel"]) if (fin_pkg and fin_pkg.get("frame_rel")) else None
        entrance_changed = _frames_visually_differ(base_file, fin_file)
        entrance_annotations = (
            _detect_diff_annotations(base_file, fin_file)
            if (entrance_changed and base_file and fin_file)
            else []
        )

        packaged_paths.append(
            {
                "path_id": pid,
                "title": str(p.get("title") or pid),
                "priority": str(p.get("priority") or "P1"),
                "status": str(p.get("status") or "pending"),
                "entry_screen": str(p.get("entry_screen") or ""),
                "focus_screen": str(p.get("focus_screen") or ""),
                "direct_entry": bool(p.get("direct_entry", False)),
                "conditions": dict(p.get("conditions") or {}),
                "tags": list(p.get("tags") or []),
                "discovery_source": str(p.get("discovery_source") or "accessibility_tree"),
                "steps": list(p.get("steps") or []),
                "baseline": base_pkg,
                "final": fin_pkg,
                "entrance_changed": entrance_changed,
                "entrance_annotations": entrance_annotations,
                "defects": pkg_defects,
            }
        )

    source_context = report_product_a.package_source_context(
        session_dir=session_abs,
        raw_map=raw_map,
        packaged_paths=packaged_paths,
        repo_root=repo_root,
        out_dir=resolved_out,
        include_raw_instructions=include_raw_instructions,
    )

    packaged_media_files = 0
    media_root = os.path.join(resolved_out, "media")
    for _, _, files in os.walk(media_root):
        packaged_media_files += len(files)

    packaged_rounds, rounds_explicit = _reconstruct_session_rounds(
        session_abs,
        raw_map,
        packaged_paths,
    )
    rounds_total = len(packaged_rounds)
    rounds_refined = sum(1 for r in packaged_rounds if r.get("refined"))

    display_profile = _resolve_session_display_profile(session_abs, raw_map, packaged_paths)
    graph_layout = _compute_layered_graph_layout(
        list(raw_map.get("screens") or []),
        packaged_paths,
        root_screen=root_screen or None,
    )
    screens_total = len(raw_map.get("screens") or [])
    if len(graph_layout["nodes"]) != screens_total:
        raise AssertionError(
            f"Graph layout node count ({len(graph_layout['nodes'])}) != screens_total ({screens_total})."
        )

    model: dict[str, Any] = {
        "session_id": raw_map.get("session_id") or os.path.basename(session_abs),
        "app_name": raw_map.get("app_name") or "Application",
        "platform": raw_map.get("platform") or "",
        "root_screen": root_screen,
        "discovery_sources": list(raw_map.get("discovery_sources") or []),
        "generated_at": exploration_map.utc_now_iso(),
        "device_display": display_profile,
        "screens": list(raw_map.get("screens") or []),
        "paths": packaged_paths,
        "rounds": packaged_rounds,
        "rounds_explicit": rounds_explicit,
        "graph_layout": graph_layout,
        "stats": {
            "screens_total": screens_total,
            "paths_total": len(packaged_paths),
            "paths_passed": passed_paths,
            "defects_total": total_defects,
            "defects_fixed": fixed_defects,
            "defects_static": static_defects,
            "defects_motion": motion_defects,
            "rounds_total": rounds_total,
            "rounds_refined": rounds_refined,
            "packaged_media_files": packaged_media_files,
        },
    }
    if source_context is not None:
        model["source_context"] = source_context

    index_path = os.path.join(resolved_out, "index.html")
    summary_path = os.path.join(resolved_out, "summary.md")
    manifest_path = os.path.join(resolved_out, "manifest.json")

    with open(index_path, "w", encoding="utf-8") as fh:
        fh.write(report_product_a.inject_source_html(_render_offline_html(model), model))
    with open(summary_path, "w", encoding="utf-8") as fh:
        fh.write(_render_summary_markdown(model))

    manifest = {
        "session_id": model["session_id"],
        "report_dir": resolved_out,
        "index_html": index_path,
        "summary_md": summary_path,
        "stats": model["stats"],
    }
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    resolved_pointer: str | None = None
    if latest_pointer:
        resolved_pointer = _write_latest_pointer(latest_pointer, index_path)
    elif os.path.basename(os.path.dirname(session_abs)) == "runs":
        default_ptr = os.path.abspath(os.path.join(session_abs, "..", "..", "latest-report.html"))
        resolved_pointer = _write_latest_pointer(default_ptr, index_path)

    return {
        "index_html": index_path,
        "summary_md": summary_path,
        "manifest_json": manifest_path,
        "latest_pointer": resolved_pointer,
        "stats": model["stats"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build 100% offline Before/After comparison HTML and Markdown report."
    )
    parser.add_argument("--session-dir", required=True, help="Session directory containing exploration_map.json.")
    parser.add_argument("--map", default=None, help="Optional override path to exploration_map.json.")
    parser.add_argument("--out-dir", default=None, help="Output report directory (default: <session_dir>/report).")
    parser.add_argument("--latest-pointer", default=None, help="Optional HTML redirect path (e.g. .auto-refine/latest-report.html).")
    parser.add_argument("--no-video-stitch", action="store_true", help="Copy videos as-is without ffmpeg trimming or side-by-side stitching.")
    parser.add_argument(
        "--include-raw-instructions",
        action="store_true",
        help="Opt in to rendering verbatim user conversation quotes inside report HTML/Markdown.",
    )
    args = parser.parse_args()

    result = build_report(
        session_dir=args.session_dir,
        map_path=args.map,
        out_dir=args.out_dir,
        latest_pointer=args.latest_pointer,
        stitch_videos=not args.no_video_stitch,
        include_raw_instructions=args.include_raw_instructions,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
