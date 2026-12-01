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
import html
import json
import os
import shutil
import subprocess
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import exploration_map  # noqa: E402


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

    left_chain = f"[0:v]scale=-2:{target_h}"
    right_chain = f"[1:v]scale=-2:{target_h}"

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
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        compare_mp4,
    ]
    subprocess.check_call(cmd)
    return compare_mp4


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
    return {
        "frame_rel": os.path.relpath(frame_dst, out_dir).replace(os.sep, "/") if frame_dst else None,
        "video_rel": os.path.relpath(video_dst, out_dir).replace(os.sep, "/") if video_dst else None,
        "note": str(snapshot.get("note") or ""),
        "case_id": str(snapshot.get("case_id") or ""),
        "run_dir": str(snapshot.get("run_dir") or ""),
        "recorded_at": str(snapshot.get("recorded_at") or ""),
    }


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

    return {
        "defect_id": defect_id,
        "path_id": path_id,
        "scene_screen": str(defect.get("scene_screen") or ""),
        "step_index": defect.get("step_index"),
        "title": str(defect.get("title") or defect_id),
        "category": str(defect.get("category") or "static"),
        "severity": str(defect.get("severity") or "medium"),
        "status": str(defect.get("status") or "open"),
        "fix_summary": str(defect.get("fix_summary") or ""),
        "changed_files": list(defect.get("changed_files") or []),
        "before": {
            "frame_rel": _rel(b_frame_dst),
            "video_rel": _rel(b_vid_dst),
            "note": str(before_obj.get("note") or ""),
            "run_dir": str(before_obj.get("run_dir") or ""),
        },
        "after": {
            "frame_rel": _rel(a_frame_dst),
            "video_rel": _rel(a_vid_dst),
            "note": str(after_obj.get("note") or ""),
            "run_dir": str(after_obj.get("run_dir") or ""),
        },
        "compare_video_rel": _rel(cmp_vid_dst),
    }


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
    lines.append(f"- **Interactive Offline Report:** [index.html](index.html)")
    lines.append(
        f"- **Exploration Path Coverage:** {stats['paths_passed']} / {stats['paths_total']} passed "
        f"({stats['screens_total']} screens mapped)"
    )
    lines.append(
        f"- **Resolved Issues:** {stats['defects_fixed']} / {stats['defects_total']} fixed "
        f"({stats['defects_static']} static, {stats['defects_motion']} motion)"
    )
    lines.append("")
    lines.append("## Exploration Path Coverage")
    lines.append("")
    lines.append("| Path | Priority | Status | Fixed Issues | Baseline vs Final |")
    lines.append("| --- | --- | --- | --- | --- |")
    for p in model["paths"]:
        fixed_cnt = sum(1 for d in p["defects"] if d["status"] == "fixed")
        total_cnt = len(p["defects"])
        base_ok = "Baseline" if (p.get("baseline") and p["baseline"].get("frame_rel")) else "—"
        fin_ok = "Final" if (p.get("final") and p["final"].get("frame_rel")) else "—"
        pair = f"{base_ok} -> {fin_ok}"
        if p.get("baseline") and p["baseline"].get("frame_rel") and p.get("final") and p["final"].get("frame_rel"):
            pair = f"[Before]({p['baseline']['frame_rel']}) / [After]({p['final']['frame_rel']})"
        lines.append(f"| {p['title']} (`{p['path_id']}`) | {p['priority']} | {p['status']} | {fixed_cnt}/{total_cnt} | {pair} |")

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
            if d["before"]["note"]:
                lines.append(f"- **Before:** {d['before']['note']}")
            if d["after"]["note"]:
                lines.append(f"- **After:** {d['after']['note']}")
            if d["fix_summary"]:
                lines.append(f"- **Fix Summary:** {d['fix_summary']}")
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
                lines.append("")
                lines.append("| Before | After |")
                lines.append("| --- | --- |")
                b_cell = f"![Before]({d['before']['frame_rel']})" if d["before"]["frame_rel"] else "_No frame_"
                a_cell = f"![After]({d['after']['frame_rel']})" if d["after"]["frame_rel"] else "_No frame_"
                lines.append(f"| {b_cell} | {a_cell} |")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _render_offline_html(model: dict[str, Any]) -> str:
    """Render 100% offline self-contained interactive HTML comparison report."""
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
    --bg: #f6f7f9;
    --surface: #ffffff;
    --surface-alt: #f0f2f5;
    --border: #d8dee6;
    --text: #14181f;
    --muted: #5a6577;
    --accent: #2563eb;
    --accent-fg: #ffffff;
    --success: #15803d;
    --success-bg: #dcfce7;
    --warn: #b45309;
    --warn-bg: #fef3c7;
    --danger: #b91c1c;
    --danger-bg: #fee2e2;
    --shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
  }}
  @media (prefers-color-scheme: dark) {{
    :root:not([data-theme="light"]) {{
      --bg: #0f1318;
      --surface: #171c23;
      --surface-alt: #1e252f;
      --border: #2c3544;
      --text: #eef2f7;
      --muted: #9aa7b8;
      --accent: #60a5fa;
      --accent-fg: #0b1220;
      --success: #4ade80;
      --success-bg: rgba(34, 197, 94, 0.15);
      --warn: #fbbf24;
      --warn-bg: rgba(245, 158, 11, 0.16);
      --danger: #f87171;
      --danger-bg: rgba(239, 68, 68, 0.16);
      --shadow: 0 2px 14px rgba(0, 0, 0, 0.35);
    }}
  }}
  :root[data-theme="dark"] {{
    --bg: #0f1318;
    --surface: #171c23;
    --surface-alt: #1e252f;
    --border: #2c3544;
    --text: #eef2f7;
    --muted: #9aa7b8;
    --accent: #60a5fa;
    --accent-fg: #0b1220;
    --success: #4ade80;
    --success-bg: rgba(34, 197, 94, 0.15);
    --warn: #fbbf24;
    --warn-bg: rgba(245, 158, 11, 0.16);
    --danger: #f87171;
    --danger-bg: rgba(239, 68, 68, 0.16);
    --shadow: 0 2px 14px rgba(0, 0, 0, 0.35);
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 14px;
    line-height: 1.5;
  }}
  .mono {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  }}
  .container {{
    max-width: 1240px;
    margin: 0 auto;
    padding: 20px;
  }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    box-shadow: var(--shadow);
  }}
  header.hero {{
    padding: 20px 24px;
    margin-bottom: 16px;
  }}
  .hero-top {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-start;
    gap: 12px;
  }}
  h1 {{ margin: 0 0 4px 0; font-size: 22px; }}
  h2 {{ margin: 0 0 8px 0; font-size: 17px; }}
  h3 {{ margin: 0 0 6px 0; font-size: 15px; }}
  .muted {{ color: var(--muted); font-size: 13px; }}
  .stats-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
    gap: 12px;
    margin-top: 16px;
  }}
  .stat-box {{
    background: var(--surface-alt);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }}
  .stat-val {{
    font-size: 22px;
    font-weight: 700;
    margin-top: 4px;
  }}
  .progress-bar {{
    height: 8px;
    border-radius: 999px;
    background: var(--border);
    overflow: hidden;
    margin-top: 8px;
  }}
  .progress-fill {{
    height: 100%;
    background: var(--success);
  }}
  .nav-bar {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 16px;
  }}
  .segmented {{
    display: inline-flex;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 4px;
    gap: 4px;
  }}
  .seg-btn {{
    border: 0;
    background: transparent;
    color: var(--muted);
    padding: 8px 16px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }}
  .seg-btn.active {{
    background: var(--accent);
    color: var(--accent-fg);
  }}
  .btn {{
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text);
    padding: 6px 12px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }}
  .btn:hover {{ border-color: var(--accent); }}
  .btn.active {{
    background: var(--accent);
    color: var(--accent-fg);
    border-color: var(--accent);
  }}
  .badge {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--surface-alt);
  }}
  .badge.passed, .badge.fixed {{ color: var(--success); background: var(--success-bg); border-color: transparent; }}
  .badge.in_progress, .badge.motion {{ color: var(--warn); background: var(--warn-bg); border-color: transparent; }}
  .badge.open, .badge.high {{ color: var(--danger); background: var(--danger-bg); border-color: transparent; }}
  .map-panel {{
    padding: 18px 20px;
    margin-bottom: 16px;
  }}
  .map-scroll {{
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--surface-alt);
    padding: 10px;
  }}
  .split-layout {{
    display: grid;
    grid-template-columns: 300px 1fr;
    gap: 16px;
    align-items: start;
  }}
  @media (max-width: 900px) {{
    .split-layout {{ grid-template-columns: 1fr; }}
  }}
  .path-list {{
    padding: 12px;
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .path-item {{
    text-align: left;
    width: 100%;
    border: 1px solid var(--border);
    background: var(--surface-alt);
    color: var(--text);
    border-radius: 10px;
    padding: 10px 12px;
    cursor: pointer;
  }}
  .path-item.active {{
    border-color: var(--accent);
    box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.2);
  }}
  .detail-panel {{
    padding: 18px 20px;
    display: flex;
    flex-direction: column;
    gap: 18px;
  }}
  .steps-trail {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }}
  .step-chip {{
    border: 1px solid var(--border);
    background: var(--surface-alt);
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
  }}
  .compare-box {{
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
    background: var(--surface-alt);
  }}
  .compare-toolbar {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 10px;
  }}
  .wipe-stage {{
    position: relative;
    width: 100%;
    max-width: 760px;
    margin: 0 auto;
    overflow: hidden;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface);
  }}
  .wipe-stage img.base-img {{
    display: block;
    width: 100%;
    height: auto;
  }}
  .wipe-overlay {{
    position: absolute;
    inset: 0;
    overflow: hidden;
  }}
  .wipe-overlay img {{
    display: block;
    width: 100%;
    max-width: none;
    height: auto;
  }}
  .wipe-divider {{
    position: absolute;
    top: 0;
    bottom: 0;
    width: 2px;
    background: var(--accent);
    pointer-events: none;
  }}
  .wipe-range {{
    width: 100%;
    max-width: 760px;
    display: block;
    margin: 10px auto 0 auto;
    accent-color: var(--accent);
  }}
  .side-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 12px;
  }}
  .media-card {{
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface);
    padding: 8px;
  }}
  .media-card img, .video-stage video {{
    display: block;
    width: 100%;
    height: auto;
    border-radius: 6px;
    cursor: zoom-in;
  }}
  .video-stage video {{ cursor: default; }}
  .video-controls {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-top: 8px;
  }}
  .defect-card {{
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    background: var(--surface);
    display: flex;
    flex-direction: column;
    gap: 12px;
  }}
  .filters-bar {{
    padding: 14px 16px;
    margin-bottom: 16px;
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
  }}
  .filters-bar select, .filters-bar input {{
    border: 1px solid var(--border);
    background: var(--surface-alt);
    color: var(--text);
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 13px;
  }}
  .issues-list {{
    display: flex;
    flex-direction: column;
    gap: 14px;
  }}
  .hidden {{ display: none !important; }}
  .lightbox {{
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.82);
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 24px;
    z-index: 9999;
  }}
  .lightbox img {{
    max-width: 95vw;
    max-height: 90vh;
    border-radius: 10px;
    box-shadow: 0 10px 40px rgba(0, 0, 0, 0.5);
  }}
</style>
</head>
<body>
  <div class="container">
    <header class="card hero" id="hero"></header>

    <div class="nav-bar">
      <div class="segmented" role="tablist" aria-label="Report Navigation Mode">
        <button id="mode-path-btn" class="seg-btn active" role="tab" aria-selected="true">By Exploration Path</button>
        <button id="mode-issues-btn" class="seg-btn" role="tab" aria-selected="false">All Fixed Issues</button>
      </div>
      <div style="display:flex; gap:8px; align-items:center;">
        <button id="theme-toggle" class="btn">Toggle Light / Dark</button>
      </div>
    </div>

    <main id="view-exploration-path">
      <section class="card map-panel">
        <div style="display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:8px; margin-bottom:10px;">
          <div>
            <h2>Visual Exploration Map</h2>
            <div class="muted">Click any screen node or exploration path to inspect its step trail, overall before/after baseline, and fixed issues.</div>
          </div>
          <div id="map-legend" style="display:flex; flex-wrap:wrap; gap:8px;"></div>
        </div>
        <div class="map-scroll">
          <svg id="exploration-svg" width="900" height="240" aria-label="Visual Exploration Map"></svg>
        </div>
      </section>

      <div class="split-layout">
        <aside class="card path-list" id="path-sidebar"></aside>
        <section class="card detail-panel" id="path-detail"></section>
      </div>
    </main>

    <main id="view-all-issues" class="hidden">
      <section class="card filters-bar">
        <label>Category:
          <select id="filter-category">
            <option value="all">All Categories</option>
            <option value="static">Static Layout</option>
            <option value="motion">Motion &amp; Transition</option>
          </select>
        </label>
        <label>Status:
          <select id="filter-status">
            <option value="all">All Statuses</option>
            <option value="fixed">Fixed</option>
            <option value="open">Open</option>
            <option value="deferred">Deferred</option>
          </select>
        </label>
        <label>Exploration Path:
          <select id="filter-path">
            <option value="all">All Paths</option>
          </select>
        </label>
        <input id="filter-search" type="search" placeholder="Search issue title, scene, or fix summary..." style="flex:1; min-width:220px;" />
      </section>
      <div class="issues-list" id="issues-list"></div>
    </main>
  </div>

  <div id="lightbox" class="lightbox hidden" role="dialog" aria-label="Zoomed image preview">
    <img id="lightbox-img" src="" alt="Zoomed preview" />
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

  const state = {{
    mode: 'exploration_path',
    selectedPathId: (MODEL.paths && MODEL.paths.length > 0) ? MODEL.paths[0].path_id : null,
    selectedScreenId: null,
    compareModes: {{}},
    theme: null
  }};

  document.getElementById('theme-toggle').addEventListener('click', () => {{
    const cur = document.documentElement.getAttribute('data-theme');
    const next = cur === 'dark' ? 'light' : 'dark';
    document.documentElement.setAttribute('data-theme', next);
    state.theme = next;
  }});

  const lightbox = document.getElementById('lightbox');
  const lightboxImg = document.getElementById('lightbox-img');
  lightbox.addEventListener('click', () => lightbox.classList.add('hidden'));
  function openZoom(src) {{
    if (!src) return;
    lightboxImg.src = src;
    lightbox.classList.remove('hidden');
  }}

  function renderHero() {{
    const s = MODEL.stats;
    const pct = s.paths_total > 0 ? Math.round((s.paths_passed / s.paths_total) * 100) : 0;
    const sources = (MODEL.discovery_sources || []).join(', ');
    document.getElementById('hero').innerHTML = `
      <div class="hero-top">
        <div>
          <div class="muted mono">${{esc(MODEL.platform || 'Multi-Platform')}} · Session ${{esc(MODEL.session_id)}}</div>
          <h1>${{esc(MODEL.app_name || 'Auto Refine')}} — Before / After Comparison Report</h1>
          <div class="muted">Autonomously discovered from: <span class="mono">${{esc(sources || 'accessibility_tree')}}</span></div>
        </div>
        <div class="muted mono">Generated ${{esc(MODEL.generated_at)}}</div>
      </div>
      <div class="stats-grid">
        <div class="stat-box">
          <div class="muted">Exploration Path Coverage</div>
          <div class="stat-val">${{s.paths_passed}} / ${{s.paths_total}} <span class="muted">(${{pct}}%)</span></div>
          <div class="progress-bar"><div class="progress-fill" style="width:${{pct}}%"></div></div>
        </div>
        <div class="stat-box">
          <div class="muted">Mapped Screens</div>
          <div class="stat-val">${{s.screens_total}}</div>
          <div class="muted">Navigable UI destinations</div>
        </div>
        <div class="stat-box">
          <div class="muted">Fixed Issues</div>
          <div class="stat-val">${{s.defects_fixed}} / ${{s.defects_total}}</div>
          <div class="muted">${{s.defects_static}} static · ${{s.defects_motion}} motion</div>
        </div>
        <div class="stat-box">
          <div class="muted">Offline Media Package</div>
          <div class="stat-val">${{s.packaged_media_files}} files</div>
          <div class="muted">Self-contained under media/</div>
        </div>
      </div>
    `;
  }}

  function computeGraphLayout() {{
    const screens = MODEL.screens || [];
    const paths = MODEL.paths || [];
    const adj = {{}};
    const indeg = {{}};
    screens.forEach(s => {{ adj[s.screen_id] = []; indeg[s.screen_id] = 0; }});
    const edges = [];
    paths.forEach(p => {{
      (p.steps || []).forEach(st => {{
        if (st.from_screen && st.to_screen) {{
          if (!adj[st.from_screen]) adj[st.from_screen] = [];
          if (!adj[st.to_screen]) adj[st.to_screen] = [];
          adj[st.from_screen].push(st.to_screen);
          indeg[st.to_screen] = (indeg[st.to_screen] || 0) + 1;
          edges.push({{
            path_id: p.path_id,
            from: st.from_screen,
            to: st.to_screen,
            action: st.action || st.accessibility_target || 'navigate'
          }});
        }}
      }});
    }});

    const layer = {{}};
    const queue = [];
    paths.forEach(p => {{
      if (p.entry_screen && layer[p.entry_screen] == null) {{
        layer[p.entry_screen] = 0;
        queue.push(p.entry_screen);
      }}
    }});
    screens.forEach(s => {{
      if ((indeg[s.screen_id] || 0) === 0 && layer[s.screen_id] == null) {{
        layer[s.screen_id] = 0;
        queue.push(s.screen_id);
      }}
    }});
    if (queue.length === 0 && screens.length > 0) {{
      layer[screens[0].screen_id] = 0;
      queue.push(screens[0].screen_id);
    }}
    while (queue.length > 0) {{
      const u = queue.shift();
      (adj[u] || []).forEach(v => {{
        if (layer[v] == null) {{
          layer[v] = layer[u] + 1;
          queue.push(v);
        }}
      }});
    }}
    screens.forEach(s => {{
      if (layer[s.screen_id] == null) layer[s.screen_id] = 0;
    }});

    const byLayer = {{}};
    screens.forEach(s => {{
      const l = layer[s.screen_id];
      if (!byLayer[l]) byLayer[l] = [];
      byLayer[l].push(s);
    }});

    const layers = Object.keys(byLayer).map(Number).sort((a, b) => a - b);
    const nodePos = {{}};
    const colGap = 230;
    const rowGap = 96;
    let maxRows = 1;
    layers.forEach(l => {{ maxRows = Math.max(maxRows, byLayer[l].length); }});
    const width = Math.max(760, (layers.length) * colGap + 60);
    const height = Math.max(210, maxRows * rowGap + 70);

    layers.forEach((l, li) => {{
      const list = byLayer[l];
      const totalH = list.length * rowGap;
      const startY = Math.max(30, (height - totalH) / 2 + 12);
      list.forEach((s, ri) => {{
        nodePos[s.screen_id] = {{
          x: 30 + li * colGap,
          y: startY + ri * rowGap,
          w: 170,
          h: 58,
          screen: s
        }};
      }});
    }});

    return {{ nodePos, edges, width, height }};
  }}

  function renderExplorationMap() {{
    const svg = document.getElementById('exploration-svg');
    const legend = document.getElementById('map-legend');
    const {{ nodePos, edges, width, height }} = computeGraphLayout();
    svg.setAttribute('width', String(width));
    svg.setAttribute('height', String(height));
    svg.setAttribute('viewBox', `0 0 ${{width}} ${{height}}`);

    const defectCountByScreen = {{}};
    (MODEL.paths || []).forEach(p => {{
      (p.defects || []).forEach(d => {{
        const sc = d.scene_screen || p.entry_screen;
        if (sc) defectCountByScreen[sc] = (defectCountByScreen[sc] || 0) + 1;
      }});
    }});

    const activeEdges = new Set();
    const activeScreens = new Set();
    const selPath = (MODEL.paths || []).find(p => p.path_id === state.selectedPathId);
    if (selPath) {{
      if (selPath.entry_screen) activeScreens.add(selPath.entry_screen);
      (selPath.steps || []).forEach(st => {{
        if (st.from_screen) activeScreens.add(st.from_screen);
        if (st.to_screen) activeScreens.add(st.to_screen);
        activeEdges.add(`${{selPath.path_id}}:${{st.from_screen}}->${{st.to_screen}}`);
      }});
    }}

    let inner = `
      <defs>
        <marker id="map-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--muted)" />
        </marker>
        <marker id="map-arrow-active" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
          <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--accent)" />
        </marker>
      </defs>
    `;

    edges.forEach((e, idx) => {{
      const u = nodePos[e.from];
      const v = nodePos[e.to];
      if (!u || !v) return;
      const isAct = activeEdges.has(`${{e.path_id}}:${{e.from}}->${{e.to}}`);
      const x1 = u.x + u.w;
      const y1 = u.y + u.h / 2;
      const x2 = v.x;
      const y2 = v.y + v.h / 2;
      const bend = (idx % 2 === 0 ? -18 : 18);
      const cx = (x1 + x2) / 2;
      const cy = (y1 + y2) / 2 + (x2 <= x1 ? -46 : bend);
      const stroke = isAct ? 'var(--accent)' : 'var(--muted)';
      const sw = isAct ? '2.5' : '1.4';
      const marker = isAct ? 'url(#map-arrow-active)' : 'url(#map-arrow)';
      inner += `<path d="M ${{x1}} ${{y1}} Q ${{cx}} ${{cy}} ${{x2}} ${{y2}}" fill="none" stroke="${{stroke}}" stroke-width="${{sw}}" marker-end="${{marker}}" opacity="${{isAct ? '1' : '0.55'}}" />`;
      if (isAct && e.action) {{
        const lx = cx;
        const ly = (y1 + y2) / 2 + (x2 <= x1 ? -26 : bend * 0.6) - 4;
        inner += `<text x="${{lx}}" y="${{ly}}" text-anchor="middle" fill="var(--accent)" font-size="12" font-weight="600">${{esc(e.action.slice(0, 26))}}</text>`;
      }}
    }});

    Object.values(nodePos).forEach(np => {{
      const sid = np.screen.screen_id;
      const isAct = activeScreens.has(sid);
      const dCnt = defectCountByScreen[sid] || 0;
      const stroke = isAct ? 'var(--accent)' : 'var(--border)';
      const sw = isAct ? '2.2' : '1.2';
      inner += `
        <g class="map-node" data-screen="${{esc(sid)}}" style="cursor:pointer;">
          <rect x="${{np.x}}" y="${{np.y}}" width="${{np.w}}" height="${{np.h}}" rx="10" fill="var(--surface)" stroke="${{stroke}}" stroke-width="${{sw}}" />
          <text x="${{np.x + 12}}" y="${{np.y + 24}}" fill="var(--text)" font-size="12" font-weight="700">${{esc((np.screen.title || sid).slice(0, 20))}}</text>
          <text x="${{np.x + 12}}" y="${{np.y + 43}}" fill="var(--muted)" font-size="12">${{dCnt}} issue(s)</text>
        </g>
      `;
    }});

    svg.innerHTML = inner;
    svg.querySelectorAll('.map-node').forEach(node => {{
      node.addEventListener('click', () => {{
        const sid = node.getAttribute('data-screen');
        const match = (MODEL.paths || []).find(p =>
          p.entry_screen === sid ||
          (p.steps || []).some(st => st.from_screen === sid || st.to_screen === sid)
        );
        if (match) {{
          state.selectedPathId = match.path_id;
          state.selectedScreenId = sid;
          renderPathView();
        }}
      }});
    }});

    legend.innerHTML = (MODEL.paths || []).map(p => `
      <button class="btn ${{p.path_id === state.selectedPathId ? 'active' : ''}}" data-legend-path="${{esc(p.path_id)}}">
        ${{esc(p.title)}}
      </button>
    `).join('');
    legend.querySelectorAll('[data-legend-path]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        state.selectedPathId = btn.getAttribute('data-legend-path');
        renderPathView();
      }});
    }});
  }}

  function renderImageComparisonHtml(key, beforeRel, afterRel, beforeLabel, afterLabel) {{
    const mode = state.compareModes[key] || 'wipe';
    const hasBoth = Boolean(beforeRel && afterRel);
    const controls = hasBoth ? `
      <div class="compare-toolbar">
        <span class="muted">Image Comparison</span>
        <div style="display:flex; gap:6px;">
          <button class="btn ${{mode === 'wipe' ? 'active' : ''}}" data-cmp-key="${{esc(key)}}" data-cmp-mode="wipe">Wipe Slider</button>
          <button class="btn ${{mode === 'side' ? 'active' : ''}}" data-cmp-key="${{esc(key)}}" data-cmp-mode="side">Side-by-Side</button>
        </div>
      </div>
    ` : '';

    if (hasBoth && mode === 'wipe') {{
      return `
        <div class="compare-box">
          ${{controls}}
          <div class="wipe-stage" data-wipe-stage="${{esc(key)}}">
            <img class="base-img" src="${{esc(afterRel)}}" alt="${{esc(afterLabel)}}" data-zoom-src="${{esc(afterRel)}}" />
            <div class="wipe-overlay" style="width:50%;">
              <img src="${{esc(beforeRel)}}" alt="${{esc(beforeLabel)}}" />
            </div>
            <div class="wipe-divider" style="left:50%;"></div>
          </div>
          <input class="wipe-range" type="range" min="0" max="100" value="50" data-wipe-input="${{esc(key)}}" aria-label="Before and After wipe slider" />
          <div style="display:flex; justify-content:space-between; max-width:760px; margin:4px auto 0 auto;" class="muted">
            <span>Left: ${{esc(beforeLabel)}}</span>
            <span>Right: ${{esc(afterLabel)}}</span>
          </div>
        </div>
      `;
    }}

    return `
      <div class="compare-box">
        ${{controls}}
        <div class="side-grid">
          <div class="media-card">
            <div class="muted" style="margin-bottom:6px; font-weight:600;">${{esc(beforeLabel)}}</div>
            ${{beforeRel ? `<img src="${{esc(beforeRel)}}" alt="${{esc(beforeLabel)}}" data-zoom-src="${{esc(beforeRel)}}" />` : '<div class="muted">No image recorded</div>'}}
          </div>
          <div class="media-card">
            <div class="muted" style="margin-bottom:6px; font-weight:600;">${{esc(afterLabel)}}</div>
            ${{afterRel ? `<img src="${{esc(afterRel)}}" alt="${{esc(afterLabel)}}" data-zoom-src="${{esc(afterRel)}}" />` : '<div class="muted">No image recorded</div>'}}
          </div>
        </div>
      </div>
    `;
  }}

  function renderDefectCardHtml(d, showPathJump) {{
    const catLabel = d.category === 'motion' ? 'Motion & Transition' : 'Static Layout';
    const cmpKey = `defect-${{d.path_id}}-${{d.defect_id}}`;
    const vidKey = `vid-${{d.path_id}}-${{d.defect_id}}`;
    let motionHtml = '';
    if (d.category === 'motion') {{
      if (d.compare_video_rel) {{
        motionHtml = `
          <div class="compare-box video-stage">
            <div class="compare-toolbar">
              <span class="muted">Side-by-Side Motion Clip (Left: Before · Right: After)</span>
            </div>
            <video id="${{esc(vidKey)}}" src="${{esc(d.compare_video_rel)}}" controls loop playsinline></video>
            <div class="video-controls">
              <button class="btn" data-vid-toggle="${{esc(vidKey)}}">Play / Pause</button>
              <button class="btn" data-vid-speed="${{esc(vidKey)}}" data-rate="0.25">0.25x</button>
              <button class="btn" data-vid-speed="${{esc(vidKey)}}" data-rate="0.5">0.5x</button>
              <button class="btn active" data-vid-speed="${{esc(vidKey)}}" data-rate="1">1x</button>
            </div>
          </div>
        `;
      }} else if (d.before.video_rel || d.after.video_rel) {{
        motionHtml = `
          <div class="compare-box">
            <div class="side-grid">
              <div class="media-card">
                <div class="muted" style="margin-bottom:6px;">Before Clip</div>
                ${{d.before.video_rel ? `<video src="${{esc(d.before.video_rel)}}" controls loop playsinline></video>` : '<div class="muted">No clip</div>'}}
              </div>
              <div class="media-card">
                <div class="muted" style="margin-bottom:6px;">After Clip</div>
                ${{d.after.video_rel ? `<video src="${{esc(d.after.video_rel)}}" controls loop playsinline></video>` : '<div class="muted">No clip</div>'}}
              </div>
            </div>
          </div>
        `;
      }}
    }}

    const imgHtml = (d.before.frame_rel || d.after.frame_rel)
      ? renderImageComparisonHtml(
          cmpKey,
          d.before.frame_rel,
          d.after.frame_rel,
          d.category === 'motion' ? 'Before Freeze Frame' : 'Before',
          d.category === 'motion' ? 'After Freeze Frame' : 'After'
        )
      : '';

    const filesHtml = (d.changed_files && d.changed_files.length > 0)
      ? `<details style="font-size:13px;"><summary class="muted" style="cursor:pointer;">Changed Files (${{d.changed_files.length}})</summary><ul class="mono" style="margin:6px 0 0 18px;">${{d.changed_files.map(f => `<li>${{esc(f)}}</li>`).join('')}}</ul></details>`
      : '';

    return `
      <article class="defect-card" id="card-${{esc(d.path_id)}}-${{esc(d.defect_id)}}">
        <div style="display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-start; gap:8px;">
          <div>
            <h3>${{esc(d.title)}}</h3>
            <div class="muted">
              Path: <strong>${{esc(d.path_title || d.path_id)}}</strong>
              ${{d.scene_screen ? ` · Scene: <span class="mono">${{esc(d.scene_screen)}}</span>` : ''}}
            </div>
          </div>
          <div style="display:flex; flex-wrap:wrap; gap:6px; align-items:center;">
            <span class="badge ${{esc(d.status)}}">${{esc(d.status)}}</span>
            <span class="badge ${{esc(d.category)}}">${{esc(catLabel)}}</span>
            <span class="badge ${{esc(d.severity)}}">${{esc(d.severity)}}</span>
            ${{showPathJump ? `<button class="btn" data-jump-path="${{esc(d.path_id)}}" data-jump-defect="${{esc(d.defect_id)}}">View in Exploration Path &rarr;</button>` : ''}}
          </div>
        </div>
        ${{motionHtml}}
        ${{imgHtml}}
        <div class="side-grid">
          <div class="media-card">
            <div class="muted" style="font-weight:600; margin-bottom:4px;">Before</div>
            <div>${{esc(d.before.note || 'Issue observed prior to fix.')}}</div>
          </div>
          <div class="media-card">
            <div class="muted" style="font-weight:600; margin-bottom:4px;">After</div>
            <div>${{esc(d.after.note || d.fix_summary || 'Verified resolved after fix.')}}</div>
          </div>
        </div>
        ${{d.fix_summary ? `<div class="muted"><strong>Fix Summary:</strong> ${{esc(d.fix_summary)}}</div>` : ''}}
        ${{filesHtml}}
      </article>
    `;
  }}

  function wireInteractiveControls(root) {{
    root.querySelectorAll('[data-cmp-key]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        const key = btn.getAttribute('data-cmp-key');
        const mode = btn.getAttribute('data-cmp-mode');
        state.compareModes[key] = mode;
        if (state.mode === 'exploration_path') renderPathDetail();
        else renderAllIssues();
      }});
    }});

    root.querySelectorAll('[data-wipe-input]').forEach(input => {{
      const key = input.getAttribute('data-wipe-input');
      const stage = root.querySelector(`[data-wipe-stage="${{key}}"]`);
      if (!stage) return;
      const overlay = stage.querySelector('.wipe-overlay');
      const divider = stage.querySelector('.wipe-divider');
      const overlayImg = overlay ? overlay.querySelector('img') : null;
      const syncWidth = () => {{
        if (overlayImg && stage.clientWidth > 0) {{
          overlayImg.style.width = stage.clientWidth + 'px';
        }}
      }};
      syncWidth();
      window.addEventListener('resize', syncWidth);
      input.addEventListener('input', () => {{
        const pct = input.value + '%';
        if (overlay) overlay.style.width = pct;
        if (divider) divider.style.left = pct;
        syncWidth();
      }});
    }});

    root.querySelectorAll('[data-zoom-src]').forEach(img => {{
      img.addEventListener('click', () => openZoom(img.getAttribute('data-zoom-src')));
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
        switchMode('exploration_path');
        const target = document.getElementById(`card-${{pid}}-${{did}}`);
        if (target) target.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
      }});
    }});
  }}

  function renderPathSidebar() {{
    const el = document.getElementById('path-sidebar');
    const paths = MODEL.paths || [];
    if (paths.length === 0) {{
      el.innerHTML = '<div class="muted">No exploration paths recorded yet.</div>';
      return;
    }}
    el.innerHTML = paths.map(p => {{
      const fixedCnt = (p.defects || []).filter(d => d.status === 'fixed').length;
      const totalCnt = (p.defects || []).length;
      return `
        <button class="path-item ${{p.path_id === state.selectedPathId ? 'active' : ''}}" data-select-path="${{esc(p.path_id)}}">
          <div style="display:flex; justify-content:space-between; gap:6px; align-items:center;">
            <strong>${{esc(p.title)}}</strong>
            <span class="badge ${{esc(p.status)}}">${{esc(p.status)}}</span>
          </div>
          <div class="muted" style="margin-top:4px;">${{esc(p.priority)}} · ${{fixedCnt}}/${{totalCnt}} fixed · ${{(p.steps || []).length}} steps</div>
        </button>
      `;
    }}).join('');
    el.querySelectorAll('[data-select-path]').forEach(btn => {{
      btn.addEventListener('click', () => {{
        state.selectedPathId = btn.getAttribute('data-select-path');
        renderPathView();
      }});
    }});
  }}

  function renderPathDetail() {{
    const el = document.getElementById('path-detail');
    const p = (MODEL.paths || []).find(item => item.path_id === state.selectedPathId);
    if (!p) {{
      el.innerHTML = '<div class="muted">Select an exploration path to view its Before/After comparisons.</div>';
      return;
    }}

    const stepsHtml = (p.steps || []).length > 0
      ? p.steps.map((st, idx) => `
          <div class="step-chip">
            <strong>${{idx + 1}}.</strong> ${{esc(st.action || 'Step')}}
            ${{st.accessibility_target ? `<div class="muted mono">${{esc(st.accessibility_target)}}</div>` : ''}}
            ${{st.to_screen ? `<div class="muted">&rarr; ${{esc(st.to_screen)}}</div>` : ''}}
          </div>
        `).join('<span class="muted">&rarr;</span>')
      : '<div class="muted">No navigation steps recorded.</div>';

    const baseFrame = p.baseline ? p.baseline.frame_rel : null;
    const finFrame = p.final ? p.final.frame_rel : null;
    const overviewHtml = (baseFrame || finFrame)
      ? renderImageComparisonHtml(`overview-${{p.path_id}}`, baseFrame, finFrame, 'Before Campaign (Baseline)', 'After Campaign (Final)')
      : '<div class="compare-box muted">Whole-path overview baseline/final frames were not attached for this path.</div>';

    const defectsHtml = (p.defects || []).length > 0
      ? p.defects.map(d => renderDefectCardHtml({{ ...d, path_title: p.title }}, false)).join('')
      : '<div class="compare-box muted">No defects found on this exploration path.</div>';

    el.innerHTML = `
      <div>
        <div style="display:flex; flex-wrap:wrap; justify-content:space-between; gap:8px; align-items:center;">
          <div>
            <h2>${{esc(p.title)}}</h2>
            <div class="muted mono">${{esc(p.path_id)}} · Entry: ${{esc(p.entry_screen || 'app_launch')}} · Source: ${{esc(p.discovery_source || 'accessibility_tree')}}</div>
          </div>
          <div style="display:flex; gap:6px;">
            <span class="badge">${{esc(p.priority)}}</span>
            <span class="badge ${{esc(p.status)}}">${{esc(p.status)}}</span>
          </div>
        </div>
      </div>

      <div>
        <h3>Exploration Steps</h3>
        <div class="steps-trail">${{stepsHtml}}</div>
      </div>

      <div>
        <h3>Whole-Path Before vs After Overview</h3>
        ${{overviewHtml}}
      </div>

      <div>
        <h3>Issues Fixed on This Exploration Path (${{(p.defects || []).length}})</h3>
        <div class="issues-list">${{defectsHtml}}</div>
      </div>
    `;
    wireInteractiveControls(el);
  }}

  function renderPathView() {{
    renderExplorationMap();
    renderPathSidebar();
    renderPathDetail();
  }}

  function renderAllIssues() {{
    const catFilter = document.getElementById('filter-category').value;
    const stFilter = document.getElementById('filter-status').value;
    const pathFilter = document.getElementById('filter-path').value;
    const query = document.getElementById('filter-search').value.trim().toLowerCase();

    const all = [];
    (MODEL.paths || []).forEach(p => {{
      (p.defects || []).forEach(d => all.push({{ ...d, path_title: p.title }}));
    }});

    const filtered = all.filter(d => {{
      if (catFilter !== 'all' && d.category !== catFilter) return false;
      if (stFilter !== 'all' && d.status !== stFilter) return false;
      if (pathFilter !== 'all' && d.path_id !== pathFilter) return false;
      if (query) {{
        const hay = `${{d.title}} ${{d.scene_screen}} ${{d.fix_summary}} ${{d.path_title}}`.toLowerCase();
        if (!hay.includes(query)) return false;
      }}
      return true;
    }});

    const listEl = document.getElementById('issues-list');
    if (filtered.length === 0) {{
      listEl.innerHTML = '<div class="card" style="padding:20px;" class="muted">No issues match the current filters.</div>';
      return;
    }}
    listEl.innerHTML = filtered.map(d => renderDefectCardHtml(d, true)).join('');
    wireInteractiveControls(listEl);
  }}

  function switchMode(mode) {{
    state.mode = mode;
    const pathBtn = document.getElementById('mode-path-btn');
    const issueBtn = document.getElementById('mode-issues-btn');
    const pathView = document.getElementById('view-exploration-path');
    const issueView = document.getElementById('view-all-issues');
    if (mode === 'exploration_path') {{
      pathBtn.classList.add('active');
      pathBtn.setAttribute('aria-selected', 'true');
      issueBtn.classList.remove('active');
      issueBtn.setAttribute('aria-selected', 'false');
      pathView.classList.remove('hidden');
      issueView.classList.add('hidden');
      renderPathView();
    }} else {{
      issueBtn.classList.add('active');
      issueBtn.setAttribute('aria-selected', 'true');
      pathBtn.classList.remove('active');
      pathBtn.setAttribute('aria-selected', 'false');
      issueView.classList.remove('hidden');
      pathView.classList.add('hidden');
      renderAllIssues();
    }}
  }}

  document.getElementById('mode-path-btn').addEventListener('click', () => switchMode('exploration_path'));
  document.getElementById('mode-issues-btn').addEventListener('click', () => switchMode('all_issues'));

  const pathSelect = document.getElementById('filter-path');
  (MODEL.paths || []).forEach(p => {{
    const opt = document.createElement('option');
    opt.value = p.path_id;
    opt.textContent = p.title;
    pathSelect.appendChild(opt);
  }});
  ['filter-category', 'filter-status', 'filter-path'].forEach(id => {{
    document.getElementById(id).addEventListener('change', renderAllIssues);
  }});
  document.getElementById('filter-search').addEventListener('input', renderAllIssues);

  renderHero();
  renderPathView();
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

        packaged_paths.append(
            {
                "path_id": pid,
                "title": str(p.get("title") or pid),
                "priority": str(p.get("priority") or "P1"),
                "status": str(p.get("status") or "pending"),
                "entry_screen": str(p.get("entry_screen") or ""),
                "discovery_source": str(p.get("discovery_source") or "accessibility_tree"),
                "steps": list(p.get("steps") or []),
                "baseline": base_pkg,
                "final": fin_pkg,
                "defects": pkg_defects,
            }
        )

    packaged_media_files = 0
    media_root = os.path.join(resolved_out, "media")
    for _, _, files in os.walk(media_root):
        packaged_media_files += len(files)

    model: dict[str, Any] = {
        "session_id": raw_map.get("session_id") or os.path.basename(session_abs),
        "app_name": raw_map.get("app_name") or "Application",
        "platform": raw_map.get("platform") or "",
        "discovery_sources": list(raw_map.get("discovery_sources") or []),
        "generated_at": exploration_map.utc_now_iso(),
        "screens": list(raw_map.get("screens") or []),
        "paths": packaged_paths,
        "stats": {
            "screens_total": len(raw_map.get("screens") or []),
            "paths_total": len(packaged_paths),
            "paths_passed": passed_paths,
            "defects_total": total_defects,
            "defects_fixed": fixed_defects,
            "defects_static": static_defects,
            "defects_motion": motion_defects,
            "packaged_media_files": packaged_media_files,
        },
    }

    index_path = os.path.join(resolved_out, "index.html")
    summary_path = os.path.join(resolved_out, "summary.md")
    manifest_path = os.path.join(resolved_out, "manifest.json")

    with open(index_path, "w", encoding="utf-8") as fh:
        fh.write(_render_offline_html(model))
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
    args = parser.parse_args()

    result = build_report(
        session_dir=args.session_dir,
        map_path=args.map,
        out_dir=args.out_dir,
        latest_pointer=args.latest_pointer,
        stitch_videos=not args.no_video_stitch,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
