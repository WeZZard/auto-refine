"""Screenshot copying, H.264 clip trimming/stitching, visual diff checks, and bounding-box detection."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from _autorefine.common.images import probe_image_dimensions
from _autorefine.ledger import normalize_annotations


def find_repo_root(session_dir: str) -> str:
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


def resolve_media_path(raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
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


def copy_image_asset(src_path: str | None, dst_dir: str, stem: str) -> str | None:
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


def probe_video_stream(video_path: str) -> dict[str, Any]:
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
    return {"width": int(s0.get("width") or 0), "height": int(s0.get("height") or 0), "duration": float(dur_raw)}


def trim_or_transcode_clip(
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


def stitch_side_by_side(before_mp4: str, after_mp4: str, compare_mp4: str, gap_px: int = 8) -> str:
    """Create a synchronized side-by-side comparison MP4 using scale + pad + hstack."""
    info_b = probe_video_stream(before_mp4)
    info_a = probe_video_stream(after_mp4)
    target_h = min(720, max(info_b["height"], info_a["height"], 2))
    target_h = max(2, target_h - (target_h % 2))

    dur_b = max(0.0, float(info_b["duration"]))
    dur_a = max(0.0, float(info_a["duration"]))

    left_chain = f"[0:v]fps=30,scale=-2:{target_h}"
    right_chain = f"[1:v]fps=30,scale=-2:{target_h}"
    if dur_b > 0.0 and dur_a > 0.0 and abs(dur_b - dur_a) > 0.02:
        if dur_b < dur_a:
            left_chain += f",tpad=stop_mode=clone:stop_duration={(dur_a - dur_b) + 0.25:.3f}"
        else:
            right_chain += f",tpad=stop_mode=clone:stop_duration={(dur_b - dur_a) + 0.25:.3f}"

    left_chain += f",pad=iw+{gap_px}:ih:0:0:color=#27272a[left]"
    right_chain += "[right]"
    filter_complex = f"{left_chain};{right_chain};[left][right]hstack=inputs=2:shortest=1[outv]"

    os.makedirs(os.path.dirname(compare_mp4), exist_ok=True)
    subprocess.check_call(
        [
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
    )
    return compare_mp4


def compute_stitched_video_layout(before_mp4: str, after_mp4: str, gap_px: int = 8) -> dict[str, float] | None:
    """Compute exact normalized [0..1] Before/After pane offsets and widths for `compare.mp4`."""
    try:
        info_b = probe_video_stream(before_mp4)
        info_a = probe_video_stream(after_mp4)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    bw, bh = int(info_b.get("width") or 0), int(info_b.get("height") or 0)
    aw, ah = int(info_a.get("width") or 0), int(info_a.get("height") or 0)
    if bw <= 0 or bh <= 0 or aw <= 0 or ah <= 0:
        return None
    target_h = max(2, min(720, max(bh, ah, 2)) & ~1)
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


def safe_video_dimensions(video_path: str | None) -> list[int] | None:
    if not video_path or not os.path.isfile(video_path) or not shutil.which("ffprobe"):
        return None
    try:
        info = probe_video_stream(video_path)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    return [w, h] if (w > 0 and h > 0) else None


def package_snapshot_media(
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
    frame_src = resolve_media_path(snapshot.get("overview_frame"), session_dir, repo_root)
    frame_dst = copy_image_asset(frame_src, dst_dir, stem)
    video_src = resolve_media_path(snapshot.get("video"), session_dir, repo_root)
    video_dst: str | None = None
    if video_src:
        os.makedirs(dst_dir, exist_ok=True)
        cand = os.path.join(dst_dir, f"{stem}.mp4")
        if stitch_videos and shutil.which("ffmpeg"):
            trim_or_transcode_clip(video_src, cand)
        else:
            shutil.copy2(video_src, cand)
        video_dst = cand
    frame_dim = probe_image_dimensions(frame_dst) if frame_dst else None
    return {
        "frame_rel": os.path.relpath(frame_dst, out_dir).replace(os.sep, "/") if frame_dst else None,
        "frame_size": [frame_dim[0], frame_dim[1]] if frame_dim else None,
        "video_rel": os.path.relpath(video_dst, out_dir).replace(os.sep, "/") if video_dst else None,
        "video_size": safe_video_dimensions(video_dst),
        "note": str(snapshot.get("note") or ""),
        "case_id": str(snapshot.get("case_id") or ""),
        "run_dir": str(snapshot.get("run_dir") or ""),
        "recorded_at": str(snapshot.get("recorded_at") or ""),
    }


def _decode_rgb_grid(img_path: str, w: int, h: int) -> bytes | None:
    expected_bytes = w * h * 3
    try:
        raw = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", img_path, "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        )
        return raw if len(raw) >= expected_bytes else None
    except (OSError, subprocess.SubprocessError):
        return None


def frames_visually_differ(before_path: str | None, after_path: str | None) -> bool:
    """Return True when baseline and final entrance images show real content changes."""
    if not before_path or not after_path or not (os.path.isfile(before_path) and os.path.isfile(after_path)):
        return False
    try:
        if os.path.getsize(before_path) == os.path.getsize(after_path):
            with open(before_path, "rb") as fb, open(after_path, "rb") as fa:
                if fb.read() == fa.read():
                    return False
    except OSError:
        return False

    dim_b = probe_image_dimensions(before_path)
    dim_a = probe_image_dimensions(after_path)
    if not dim_b or not dim_a:
        return True
    ar_b = dim_b[0] / max(1, dim_b[1])
    ar_a = dim_a[0] / max(1, dim_a[1])
    if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
        return True
    if not shutil.which("ffmpeg"):
        return True

    w = 120
    h = max(32, min(160, int(round(120 * dim_b[1] / max(1, dim_b[0])))))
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
            diff = abs(rgb_b[idx] - rgb_a[idx]) + abs(rgb_b[idx + 1] - rgb_a[idx + 1]) + abs(rgb_b[idx + 2] - rgb_a[idx + 2])
            if diff > 36:
                if y < status_rows:
                    status_changed += 1
                else:
                    body_changed += 1
    return False if body_changed == 0 else (((body_changed + status_changed) / float(w * h)) >= 0.005)


def detect_diff_annotations(before_path: str, after_path: str) -> list[dict[str, Any]]:
    """Detect localized pixel-diff bounding boxes between matching Before/After images."""
    if not before_path or not after_path or not shutil.which("ffmpeg"):
        return []
    if not (os.path.isfile(before_path) and os.path.isfile(after_path)):
        return []
    dim_b = probe_image_dimensions(before_path)
    dim_a = probe_image_dimensions(after_path)
    if not dim_b or not dim_a:
        return []
    ar_b = dim_b[0] / max(1, dim_b[1])
    ar_a = dim_a[0] / max(1, dim_a[1])
    if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
        return []

    w = 120
    h = max(32, min(160, int(round(120 * dim_b[1] / max(1, dim_b[0])))))
    rgb_b = _decode_rgb_grid(before_path, w, h)
    rgb_a = _decode_rgb_grid(after_path, w, h)
    if not rgb_b or not rgb_a:
        return []

    grid = [[0] * w for _ in range(h)]
    for y in range(h):
        row_off = y * w * 3
        for x in range(w):
            idx = row_off + x * 3
            if abs(rgb_b[idx] - rgb_a[idx]) + abs(rgb_b[idx + 1] - rgb_a[idx + 1]) + abs(rgb_b[idx + 2] - rgb_a[idx + 2]) > 48:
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
                x0, x1 = min(x0, cx), max(x1, cx)
                y0, y1 = min(y0, cy), max(y1, cy)
                for dy in range(-3, 4):
                    ny = cy + dy
                    if 0 <= ny < h:
                        row = grid[ny]
                        vrow = vis[ny]
                        for dx in range(-3, 4):
                            nx = cx + dx
                            if 0 <= nx < w and row[nx] and not vrow[nx]:
                                vrow[nx] = True
                                stack.append((nx, ny))
            if cnt < 8 or (((x1 - x0 + 1) * (y1 - y0 + 1)) / total_cells) > 0.65:
                continue
            pad = 0.015
            nx0, ny0 = max(0.0, (x0 / float(w)) - pad), max(0.0, (y0 / float(h)) - pad)
            nx1, ny1 = min(1.0, ((x1 + 1) / float(w)) + pad), min(1.0, ((y1 + 1) / float(h)) + pad)
            candidates.append((cnt, nx0, ny0, max(0.01, nx1 - nx0), max(0.01, ny1 - ny0)))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [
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
        for idx, (_cnt, nx, ny, nw, nh) in enumerate(candidates[:3], start=1)
    ]


def package_defect_media(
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

    b_frame_dst = copy_image_asset(resolve_media_path(before_obj.get("frame"), session_dir, repo_root), dst_dir, "before")
    a_frame_dst = copy_image_asset(resolve_media_path(after_obj.get("frame"), session_dir, repo_root), dst_dir, "after")
    b_vid_src = resolve_media_path(before_obj.get("video"), session_dir, repo_root)
    a_vid_src = resolve_media_path(after_obj.get("video"), session_dir, repo_root)

    b_vid_dst: str | None = None
    a_vid_dst: str | None = None
    cmp_vid_dst: str | None = None
    cmp_vid_layout: dict[str, float] | None = None

    has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    if stitch_videos and has_ffmpeg and defect.get("category") == "motion":
        if b_vid_src:
            b_vid_dst = trim_or_transcode_clip(
                b_vid_src, os.path.join(dst_dir, "before.mp4"), before_obj.get("clip_start_sec"), before_obj.get("clip_end_sec")
            )
        if a_vid_src:
            a_vid_dst = trim_or_transcode_clip(
                a_vid_src, os.path.join(dst_dir, "after.mp4"), after_obj.get("clip_start_sec"), after_obj.get("clip_end_sec")
            )
        if b_vid_dst and a_vid_dst:
            cmp_vid_dst = stitch_side_by_side(b_vid_dst, a_vid_dst, os.path.join(dst_dir, "compare.mp4"))
            cmp_vid_layout = compute_stitched_video_layout(b_vid_dst, a_vid_dst)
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
    audit_annotations = (
        [{**ann, "source": "audit", "auto_detected": False} for ann in normalize_annotations(raw_annotations)]
        if isinstance(raw_annotations, list) and raw_annotations
        else []
    )
    diff_annotations = detect_diff_annotations(b_frame_dst, a_frame_dst) if (b_frame_dst and a_frame_dst) else []

    b_frame_dim = probe_image_dimensions(b_frame_dst) if b_frame_dst else None
    a_frame_dim = probe_image_dimensions(a_frame_dst) if a_frame_dst else None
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
        "annotations": audit_annotations + diff_annotations,
        "before": {
            "frame_rel": _rel(b_frame_dst),
            "frame_size": [b_frame_dim[0], b_frame_dim[1]] if b_frame_dim else None,
            "video_rel": _rel(b_vid_dst),
            "video_size": safe_video_dimensions(b_vid_dst),
            "note": str(before_obj.get("note") or ""),
            "run_dir": str(before_obj.get("run_dir") or ""),
        },
        "after": {
            "frame_rel": _rel(a_frame_dst),
            "frame_size": [a_frame_dim[0], a_frame_dim[1]] if a_frame_dim else None,
            "video_rel": _rel(a_vid_dst),
            "video_size": safe_video_dimensions(a_vid_dst),
            "note": str(after_obj.get("note") or ""),
            "run_dir": str(after_obj.get("run_dir") or ""),
        },
        "compare_video_rel": _rel(cmp_vid_dst),
        "compare_video_size": safe_video_dimensions(cmp_vid_dst),
        "compare_video_layout": cmp_vid_layout,
        "round_id": str(defect.get("round_id") or "").strip() or None,
        "wave": defect.get("wave") if isinstance(defect.get("wave"), int) else None,
    }
