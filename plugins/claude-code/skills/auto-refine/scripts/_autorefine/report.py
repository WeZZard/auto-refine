"""Offline Before/After comparison report builder, v2 projection, graph layout, and media packaging (Layer 4)."""

from __future__ import annotations

import copy
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from contextlib import suppress
from typing import Any

from _autorefine.capture import resolve_simulator_display_profile
from _autorefine.primitives import (
    assert_within_real_root,
    atomic_write_text,
    is_real_image_file,
    load_json,
    locked_file,
    probe_image_dimensions,
    save_json,
    utc_now_iso,
)
from _autorefine.ledgers import load_defects, normalize_annotations, summarize_behaviors
from _autorefine.exploration_map import ENTRY_NODE_ID, extract_capture_settled_frame, load_map, validate_map
from _autorefine.session import evaluate_session_completion, resolve_baseline_path, write_session_manifest

TEMPLATES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "templates"))
_RUN_TOKEN_RE = re.compile(r"(?:^|[/\\])(run-[1-9][0-9]*)(?:$|[/\\])", re.IGNORECASE)
_RUN_INLINE_RE = re.compile(r"\b(run-[1-9][0-9]*)\b", re.IGNORECASE)
_INTERNAL_SOURCE_RE = re.compile(r"\bsource[\s_-]*(?:artifact|entry)\b|^source$", re.IGNORECASE)
_INTERNAL_DEST_RE = re.compile(r"\bdestination[\s_-]*(?:app|project)\b|^destination$", re.IGNORECASE)
_ROUND_STATUS_MAP = {
    "pass": "passed", "passed": "passed", "fail": "failed", "failed": "failed",
    "in_progress": "in_progress", "deferred": "deferred",
}

KNOWN_DISPLAY_SPECS: dict[tuple[int, int], tuple[str, float, float, str]] = {
    (1320, 2868): ("iPhone Pro Max", 460.0, 3.0, "phone"), (1290, 2796): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1284, 2778): ("iPhone Plus / Pro Max", 458.0, 3.0, "phone"), (1260, 2736): ("iPhone Air", 460.0, 3.0, "phone"),
    (1206, 2622): ("iPhone Pro", 460.0, 3.0, "phone"), (1179, 2556): ("iPhone", 460.0, 3.0, "phone"),
    (1170, 2532): ("iPhone", 460.0, 3.0, "phone"), (1080, 2340): ("iPhone mini", 476.0, 3.0, "phone"),
    (1242, 2688): ("iPhone Max", 458.0, 3.0, "phone"), (1125, 2436): ("iPhone X / XS", 458.0, 3.0, "phone"),
    (828, 1792): ("iPhone 11 / XR", 326.0, 2.0, "phone"), (750, 1334): ("iPhone SE", 326.0, 2.0, "phone"),
    (2064, 2752): ("iPad Pro 13-inch", 264.0, 2.0, "tablet"), (2048, 2732): ("iPad Pro 12.9-inch", 264.0, 2.0, "tablet"),
    (1668, 2420): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"), (1668, 2388): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1640, 2360): ("iPad Air", 264.0, 2.0, "tablet"), (1620, 2160): ("iPad", 264.0, 2.0, "tablet"),
    (1488, 2266): ("iPad mini", 326.0, 2.0, "tablet"),
}


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def resolve_published_report_dir(report_dir: str) -> str:
    """Resolve active immutable generation directory via `report/current.json`, falling back to legacy `report/`."""
    real_report = os.path.realpath(report_dir)
    current_path = os.path.join(real_report, "current.json")
    if os.path.isfile(current_path):
        try:
            current = load_json(current_path)
        except (OSError, ValueError):
            return real_report
        gen_rel = str(current.get("generation_dir") or "").strip()
        if gen_rel:
            try:
                resolved = assert_within_real_root(real_report, os.path.join(real_report, gen_rel))
                if os.path.isdir(resolved):
                    return resolved
            except ValueError:
                pass
    return real_report


def _write_generation_file(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _read_template(name: str) -> str:
    with open(os.path.join(TEMPLATES_DIR, name), "r", encoding="utf-8") as fh:
        return fh.read()


def _load_json_safe(path: str) -> dict[str, Any]:
    if not os.path.isfile(path):
        return {}
    try:
        return load_json(path)
    except (OSError, ValueError):
        return {}


def _load_optional_json(path: str) -> dict[str, Any]:
    """Read a JSON object when `path` exists; return `{}` only when `path` is absent."""
    if not os.path.isfile(path):
        return {}
    return load_json(path)


def _rel_path(path: str | None, out_dir: str) -> str | None:
    if not path:
        return None
    return os.path.relpath(path, out_dir).replace(os.sep, "/")


def _parse_iso_utc(raw: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", text):
        text = text[:-2] + ":" + text[-2:]
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _extract_run_tokens(*values: Any) -> list[str]:
    """Extract ordered normalized `run-<N>` tokens from frame/video/run_dir strings."""
    found: list[str] = []
    for raw in values:
        if not raw:
            continue
        text = str(raw).strip()
        if not text:
            continue
        for regex in (_RUN_TOKEN_RE, _RUN_INLINE_RE):
            for match in regex.finditer(text):
                token = match.group(1).lower()
                if token not in found:
                    found.append(token)
    return found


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


def sanitize_display_label(raw: Any, fallback: str) -> str:
    """Strip raw internal source/destination schema identifiers from user-facing labels."""
    text = str(raw or "").strip()
    if text.lower().startswith("your "):
        text = text[5:].strip()
    replaced = _INTERNAL_DEST_RE.sub("App", _INTERNAL_SOURCE_RE.sub("Prototype", text))
    cleaned = re.sub(r"\s+", " ", replaced).strip()
    if not cleaned:
        return fallback
    return cleaned[0].upper() + cleaned[1:]


def escape_markdown_cell(raw: Any) -> str:
    """Escape pipes and collapse newlines so multi-line text stays on a single Markdown table row."""
    text = str(raw if raw is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    return "<br>".join(part.strip() for part in text.split("\n")).replace("|", "\\|")


def _atomic_copy_file(src_path: str, dst_path: str) -> None:
    """Copy `src_path` to a fresh sibling temp file and atomically replace `dst_path`."""
    dst_abs = os.path.abspath(dst_path)
    dst_dir = os.path.dirname(dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dst_dir, prefix=f".{os.path.basename(dst_abs)}.", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(src_path, tmp_path)
        os.replace(tmp_path, dst_abs)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


def _atomic_ffmpeg_write(dst_video: str, build_cmd: Any) -> str:
    """Run `ffmpeg` into a sibling temp MP4 and atomically replace `dst_video` on success."""
    dst_abs = os.path.abspath(dst_video)
    dst_dir = os.path.dirname(dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_out = tempfile.mkstemp(dir=dst_dir, prefix=f".{os.path.basename(dst_abs)}.", suffix=".mp4")
    os.close(fd)
    try:
        subprocess.check_call(build_cmd(tmp_out))
        os.replace(tmp_out, dst_abs)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_out)
        raise
    return dst_video


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class DisplaySpecResolver:
    """Matches pixel dimensions to physical display specs and resolves simulator profiles."""

    @classmethod
    def infer_from_dimensions(cls, width_px: int, height_px: int, platform: str = "") -> dict[str, Any]:
        """Infer physical screen size and PPI from pixel dimensions and platform."""
        w, h = max(1, int(width_px)), max(1, int(height_px))
        short_px, long_px = (w, h) if w <= h else (h, w)
        plat_lower = str(platform or "").strip().lower()

        if (short_px, long_px) in KNOWN_DISPLAY_SPECS:
            name, ppi, scale, form_factor = KNOWN_DISPLAY_SPECS[(short_px, long_px)]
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
            "device_name": name, "width_px": w, "height_px": h, "scale": scale, "ppi": ppi,
            "physical_width_mm": round((w / ppi) * 25.4, 2), "physical_height_mm": round((h / ppi) * 25.4, 2),
            "form_factor": form_factor, "source": source,
        }

    @classmethod
    def _collect_recording_meta_paths(cls, session_dir: str, raw_map: dict[str, Any]) -> list[str]:
        run_dirs: list[str] = []
        for path_obj in raw_map.get("paths", []):
            for key in ("baseline", "final"):
                rd = (path_obj.get(key) or {}).get("run_dir")
                if rd:
                    run_dirs.append(rd)
            for defect in path_obj.get("defects", []):
                for key in ("before", "after"):
                    rd = (defect.get(key) or {}).get("run_dir")
                    if rd:
                        run_dirs.append(rd)

        if os.path.isdir(session_dir):
            run_dirs.extend(os.path.join(session_dir, e) for e in sorted(os.listdir(session_dir)) if e.startswith("run-"))

        seen_metas: set[str] = set()
        candidate_metas: list[str] = []
        for rd in run_dirs:
            resolved_rd = rd if os.path.isabs(rd) else os.path.abspath(os.path.join(session_dir, rd))
            cases_dir = os.path.join(resolved_rd, "cases")
            if not os.path.isdir(cases_dir):
                continue
            for entry in sorted(os.listdir(cases_dir)):
                mpath = os.path.join(cases_dir, entry, "recording_meta.json")
                if os.path.isfile(mpath) and mpath not in seen_metas:
                    seen_metas.add(mpath)
                    candidate_metas.append(mpath)
        return candidate_metas

    @classmethod
    def resolve_for_session(
        cls, session_dir: str, raw_map: dict[str, Any], packaged_paths: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Resolve physical device display metadata from recordings or captured frame sizes."""
        fallback_udid: str | None = None
        for mpath in cls._collect_recording_meta_paths(session_dir, raw_map):
            meta = _load_json_safe(mpath)
            disp = meta.get("device_display")
            if isinstance(disp, dict) and disp.get("physical_width_mm") and disp.get("physical_height_mm"):
                return disp
            if not fallback_udid and isinstance(meta.get("udid"), str) and meta["udid"].strip():
                fallback_udid = meta["udid"].strip()

        if fallback_udid:
            with suppress(Exception):
                resolved = resolve_simulator_display_profile(fallback_udid)
                if resolved is not None:
                    return resolved

        platform = str(raw_map.get("platform") or "")
        for path_obj in packaged_paths:
            snapshots: list[Any] = [path_obj.get("final"), path_obj.get("baseline")]
            for defect in path_obj.get("defects", []):
                snapshots.extend((defect.get("after"), defect.get("before")))
            for snap in snapshots:
                if not isinstance(snap, dict):
                    continue
                dim = snap.get("frame_size") or snap.get("video_size")
                if isinstance(dim, list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                    return cls.infer_from_dimensions(dim[0], dim[1], platform)
        return None


class MediaPackager:
    """Resolves, atomically copies, transcodes, stitches, and diffs report media assets."""

    def __init__(self, session_dir: str, repo_root: str, out_dir: str, *, stitch_videos: bool = True) -> None:
        self.session_dir = session_dir
        self.repo_root = repo_root
        self.out_dir = out_dir
        self.stitch_videos = stitch_videos

    @classmethod
    def resolve_media_path(cls, raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
        if not raw_path:
            return None
        cand = str(raw_path).strip()
        if not cand:
            return None
        if os.path.isabs(cand):
            return cand if os.path.isfile(cand) else None
        for base in (session_dir, repo_root, os.getcwd()):
            joined = os.path.abspath(os.path.join(base, cand))
            if os.path.isfile(joined):
                return joined
        return None

    @classmethod
    def copy_image_asset(
        cls, src_path: str | None, dst_dir: str, stem: str, *, require_real: bool = False
    ) -> str | None:
        if not src_path or not os.path.isfile(src_path):
            return None
        if require_real and not is_real_image_file(src_path):
            return None
        ext = os.path.splitext(src_path)[1].lower()
        safe_ext = ext if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif") else ".png"
        dst_path = os.path.join(dst_dir, f"{stem}{safe_ext}")
        if os.path.abspath(src_path) != os.path.abspath(dst_path):
            _atomic_copy_file(src_path, dst_path)
        return dst_path

    @classmethod
    def probe_video_stream(cls, video_path: str) -> dict[str, Any]:
        """Read width, height, and duration of primary video stream via ffprobe."""
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,duration",
                "-show_entries", "format=duration", "-of", "json", video_path,
            ],
            text=True,
        )
        payload = json.loads(out)
        streams = payload.get("streams") or []
        if not streams:
            return {"width": 0, "height": 0, "duration": 0.0}
        stream0 = streams[0]
        duration_raw = stream0.get("duration") or (payload.get("format") or {}).get("duration") or 0.0
        return {
            "width": int(stream0.get("width") or 0),
            "height": int(stream0.get("height") or 0),
            "duration": float(duration_raw),
        }

    @classmethod
    def safe_video_dimensions(cls, video_path: str | None) -> list[int] | None:
        if not video_path or not os.path.isfile(video_path) or not shutil.which("ffprobe"):
            return None
        try:
            info = cls.probe_video_stream(video_path)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        w, h = int(info.get("width") or 0), int(info.get("height") or 0)
        return [w, h] if (w > 0 and h > 0) else None

    @classmethod
    def trim_or_transcode_clip(
        cls, src_video: str, dst_video: str, start_sec: float | None = None, end_sec: float | None = None
    ) -> str:
        """Trim and normalize a clip to browser-compatible H.264 MP4 with even dimensions."""
        cmd_prefix = ["ffmpeg", "-y", "-v", "error"]
        if start_sec is not None and start_sec > 0.0:
            cmd_prefix.extend(["-ss", f"{start_sec:.3f}"])
        cmd_prefix.extend(["-i", src_video])
        if end_sec is not None and end_sec > 0.0:
            if start_sec is not None and end_sec > start_sec:
                cmd_prefix.extend(["-t", f"{end_sec - start_sec:.3f}"])
            elif start_sec is None or start_sec <= 0.0:
                cmd_prefix.extend(["-t", f"{end_sec:.3f}"])
        cmd_prefix.extend([
            "-an", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        ])
        return _atomic_ffmpeg_write(dst_video, lambda tmp_out: [*cmd_prefix, tmp_out])

    @classmethod
    def stitch_side_by_side(cls, before_mp4: str, after_mp4: str, compare_mp4: str, gap_px: int = 8) -> str:
        """Create a synchronized side-by-side comparison MP4 using scale + pad + hstack."""
        info_b, info_a = cls.probe_video_stream(before_mp4), cls.probe_video_stream(after_mp4)
        target_h = max(2, min(720, max(info_b["height"], info_a["height"], 2)) & ~1)
        dur_b, dur_a = max(0.0, float(info_b["duration"])), max(0.0, float(info_a["duration"]))

        left_chain, right_chain = f"[0:v]fps=30,scale=-2:{target_h}", f"[1:v]fps=30,scale=-2:{target_h}"
        if dur_b > 0.0 and dur_a > 0.0 and abs(dur_b - dur_a) > 0.02:
            pad_filter = f",tpad=stop_mode=clone:stop_duration={abs(dur_a - dur_b) + 0.25:.3f}"
            if dur_b < dur_a:
                left_chain += pad_filter
            else:
                right_chain += pad_filter

        filter_complex = (
            f"{left_chain},pad=iw+{gap_px}:ih:0:0:color=#27272a[left];"
            f"{right_chain}[right];[left][right]hstack=inputs=2:shortest=1[outv]"
        )
        return _atomic_ffmpeg_write(
            compare_mp4,
            lambda tmp_out: [
                "ffmpeg", "-y", "-v", "error", "-i", before_mp4, "-i", after_mp4,
                "-filter_complex", filter_complex, "-map", "[outv]", "-an", "-r", "30",
                "-video_track_timescale", "30000", "-c:v", "libx264", "-profile:v", "high",
                "-level:v", "4.2", "-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp_out,
            ],
        )

    @classmethod
    def compute_stitched_video_layout(
        cls, before_mp4: str, after_mp4: str, gap_px: int = 8
    ) -> dict[str, float] | None:
        """Compute exact normalized [0..1] Before/After pane offsets and widths for `compare.mp4`."""
        try:
            info_b, info_a = cls.probe_video_stream(before_mp4), cls.probe_video_stream(after_mp4)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

        bw, bh = int(info_b.get("width") or 0), int(info_b.get("height") or 0)
        aw, ah = int(info_a.get("width") or 0), int(info_a.get("height") or 0)
        if min(bw, bh, aw, ah) <= 0:
            return None

        target_h = max(2, min(720, max(bh, ah, 2)) & ~1)
        left_w = max(2, int(round((target_h * bw / bh) / 2.0)) * 2)
        right_w = max(2, int(round((target_h * aw / ah) / 2.0)) * 2)
        total_w = float(left_w + gap_px + right_w)
        if total_w <= 0:
            return None
        return {
            "before_x": 0.0, "before_w": round(left_w / total_w, 5),
            "after_x": round((left_w + gap_px) / total_w, 5), "after_w": round(right_w / total_w, 5),
        }

    @classmethod
    def _load_comparable_rgb_grids(
        cls, before_path: str | None, after_path: str | None
    ) -> tuple[int, int, bytes, bytes] | None:
        if not before_path or not after_path or not shutil.which("ffmpeg"):
            return None
        if not (os.path.isfile(before_path) and os.path.isfile(after_path)):
            return None

        dim_b, dim_a = probe_image_dimensions(before_path), probe_image_dimensions(after_path)
        if not dim_b or not dim_a:
            return None
        ar_b, ar_a = dim_b[0] / max(1, dim_b[1]), dim_a[0] / max(1, dim_a[1])
        if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
            return None

        w = 120
        h = max(32, min(160, int(round(120 * dim_b[1] / max(1, dim_b[0])))))
        decoded: list[bytes] = []
        for img_path in (before_path, after_path):
            try:
                raw = subprocess.check_output([
                    "ffmpeg", "-v", "error", "-i", img_path, "-vf", f"scale={w}:{h}",
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
                ])
            except (OSError, subprocess.SubprocessError):
                return None
            if len(raw) < w * h * 3:
                return None
            decoded.append(raw)
        return (w, h, decoded[0], decoded[1])

    @classmethod
    def frames_visually_differ(cls, before_path: str | None, after_path: str | None) -> bool:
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

        grids = cls._load_comparable_rgb_grids(before_path, after_path)
        if grids is None:
            return True
        w, h, rgb_b, rgb_a = grids
        status_rows = max(1, int(h * 0.04))
        status_changed, body_changed = 0, 0
        for y in range(h):
            for x in range(w):
                idx = (y * w + x) * 3
                delta = abs(rgb_b[idx] - rgb_a[idx]) + abs(rgb_b[idx + 1] - rgb_a[idx + 1]) + abs(rgb_b[idx + 2] - rgb_a[idx + 2])
                if delta > 36:
                    if y < status_rows:
                        status_changed += 1
                    else:
                        body_changed += 1
        if body_changed == 0:
            return False
        return ((body_changed + status_changed) / float(w * h)) >= 0.005

    @classmethod
    def detect_diff_annotations(cls, before_path: str, after_path: str) -> list[dict[str, Any]]:
        """Detect localized pixel-diff bounding boxes between matching Before/After images."""
        grids = cls._load_comparable_rgb_grids(before_path, after_path)
        if grids is None:
            return []
        w, h, rgb_b, rgb_a = grids

        grid = [
            [
                1 if (
                    abs(rgb_b[(y * w + x) * 3] - rgb_a[(y * w + x) * 3])
                    + abs(rgb_b[(y * w + x) * 3 + 1] - rgb_a[(y * w + x) * 3 + 1])
                    + abs(rgb_b[(y * w + x) * 3 + 2] - rgb_a[(y * w + x) * 3 + 2])
                ) > 48 else 0
                for x in range(w)
            ]
            for y in range(h)
        ]

        visited = [[False] * w for _ in range(h)]
        candidates: list[tuple[int, float, float, float, float]] = []
        for y in range(h):
            for x in range(w):
                if not grid[y][x] or visited[y][x]:
                    continue
                stack, visited[y][x] = [(x, y)], True
                x0 = x1 = x
                y0 = y1 = y
                count = 0
                while stack:
                    cx, cy = stack.pop()
                    count += 1
                    x0, x1, y0, y1 = min(x0, cx), max(x1, cx), min(y0, cy), max(y1, cy)
                    for ny in range(max(0, cy - 3), min(h, cy + 4)):
                        for nx in range(max(0, cx - 3), min(w, cx + 4)):
                            if grid[ny][nx] and not visited[ny][nx]:
                                visited[ny][nx] = True
                                stack.append((nx, ny))
                area_ratio = ((x1 - x0 + 1) * (y1 - y0 + 1)) / float(w * h)
                if count >= 8 and area_ratio <= 0.65:
                    nx0, ny0 = max(0.0, (x0 / float(w)) - 0.015), max(0.0, (y0 / float(h)) - 0.015)
                    nx1, ny1 = min(1.0, ((x1 + 1) / float(w)) + 0.015), min(1.0, ((y1 + 1) / float(h)) + 0.015)
                    candidates.append((count, nx0, ny0, max(0.01, nx1 - nx0), max(0.01, ny1 - ny0)))

        candidates.sort(key=lambda item: item[0], reverse=True)
        return [
            {
                "x": round(nx, 4), "y": round(ny, 4), "w": round(nw, 4), "h": round(nh, 4),
                "label": f"Pixel diff #{idx}", "side": "both", "source": "diff", "auto_detected": True,
            }
            for idx, (_cnt, nx, ny, nw, nh) in enumerate(candidates[:3], start=1)
        ]

    def _package_media_side(
        self, meta_obj: dict[str, Any], dst_dir: str, stem: str,
        *, frame_key: str, transcode: bool, include_case_id: bool = False,
    ) -> tuple[dict[str, Any], str | None, str | None]:
        src_frame = self.resolve_media_path(meta_obj.get(frame_key), self.session_dir, self.repo_root)
        frame_dst = self.copy_image_asset(src_frame, dst_dir, stem)

        vid_src = self.resolve_media_path(meta_obj.get("video"), self.session_dir, self.repo_root)
        vid_dst: str | None = None
        if vid_src:
            dst_mp4 = os.path.join(dst_dir, f"{stem}.mp4")
            if transcode:
                vid_dst = self.trim_or_transcode_clip(
                    vid_src, dst_mp4, meta_obj.get("clip_start_sec"), meta_obj.get("clip_end_sec")
                )
            else:
                if os.path.abspath(vid_src) != os.path.abspath(dst_mp4):
                    _atomic_copy_file(vid_src, dst_mp4)
                vid_dst = dst_mp4

        frame_dim = probe_image_dimensions(frame_dst) if frame_dst else None
        side: dict[str, Any] = {
            "frame_rel": _rel_path(frame_dst, self.out_dir),
            "frame_size": [frame_dim[0], frame_dim[1]] if frame_dim else None,
            "video_rel": _rel_path(vid_dst, self.out_dir),
            "video_size": self.safe_video_dimensions(vid_dst),
            "note": str(meta_obj.get("note") or ""),
            "run_dir": str(meta_obj.get("run_dir") or ""),
        }
        if include_case_id:
            side["case_id"] = str(meta_obj.get("case_id") or "")
            side["recorded_at"] = str(meta_obj.get("recorded_at") or "")
        return (side, frame_dst, vid_dst)

    def package_snapshot(self, snapshot: dict[str, Any] | None, dst_dir: str, stem: str) -> dict[str, Any] | None:
        if not snapshot:
            return None
        side, _, _ = self._package_media_side(
            snapshot, dst_dir, stem, frame_key="overview_frame",
            transcode=bool(self.stitch_videos and shutil.which("ffmpeg")), include_case_id=True,
        )
        return side

    def package_defect(self, defect: dict[str, Any], path_id: str) -> dict[str, Any]:
        defect_id = str(defect["defect_id"])
        dst_dir = os.path.join(self.out_dir, "media", path_id, defect_id)
        transcode_motion = bool(
            self.stitch_videos and shutil.which("ffmpeg") and shutil.which("ffprobe") and defect.get("category") == "motion"
        )
        before_side, b_frame_dst, b_vid_dst = self._package_media_side(
            defect.get("before") or {}, dst_dir, "before", frame_key="frame", transcode=transcode_motion
        )
        after_side, a_frame_dst, a_vid_dst = self._package_media_side(
            defect.get("after") or {}, dst_dir, "after", frame_key="frame", transcode=transcode_motion
        )

        cmp_vid_dst: str | None = None
        cmp_vid_layout: dict[str, float] | None = None
        if transcode_motion and b_vid_dst and a_vid_dst:
            cmp_vid_dst = self.stitch_side_by_side(b_vid_dst, a_vid_dst, os.path.join(dst_dir, "compare.mp4"))
            cmp_vid_layout = self.compute_stitched_video_layout(b_vid_dst, a_vid_dst)

        raw_anns = defect.get("annotations")
        audit_anns = (
            [{**ann, "source": "audit", "auto_detected": False} for ann in normalize_annotations(raw_anns)]
            if isinstance(raw_anns, list) and raw_anns
            else []
        )
        diff_anns = self.detect_diff_annotations(b_frame_dst, a_frame_dst) if (b_frame_dst and a_frame_dst) else []

        return {
            "defect_id": defect_id, "path_id": path_id, "scene_screen": str(defect.get("scene_screen") or ""),
            "step_index": defect.get("step_index"), "title": str(defect.get("title") or defect_id),
            "category": str(defect.get("category") or "static"), "severity": str(defect.get("severity") or "medium"),
            "status": str(defect.get("status") or "open"), "what_changed": list(defect.get("what_changed") or []),
            "fix_summary": str(defect.get("fix_summary") or ""), "changed_files": list(defect.get("changed_files") or []),
            "annotations": audit_anns + diff_anns, "before": before_side, "after": after_side,
            "compare_video_rel": _rel_path(cmp_vid_dst, self.out_dir),
            "compare_video_size": self.safe_video_dimensions(cmp_vid_dst), "compare_video_layout": cmp_vid_layout,
            "round_id": str(defect.get("round_id") or "").strip() or None,
            "wave": defect.get("wave") if isinstance(defect.get("wave"), int) else None,
        }


class GraphLayoutEngine:
    """Projects exploration map v2 artifacts and computes 4-stage Sugiyama layered layouts."""

    NODE_W = 196
    NODE_H = 58
    COL_GAP = 84
    ROW_GAP = 26
    PAD_X = 48
    PAD_Y = 48

    @classmethod
    def _capture_to_snapshot(cls, capture: Any) -> dict[str, Any] | None:
        if isinstance(capture, str) and capture.strip():
            return {"overview_frame": capture.strip(), "video": None, "note": "", "case_id": "", "run_dir": ""}
        if isinstance(capture, dict):
            frame = extract_capture_settled_frame(capture)
            video = str(capture.get("video") or "").strip() or None
            if frame or video:
                return {
                    "overview_frame": frame, "video": video, "note": str(capture.get("note") or ""),
                    "case_id": str(capture.get("case_id") or ""), "run_dir": str(capture.get("run_dir") or ""),
                }
        return None

    @classmethod
    def _normalize_defect_for_report(cls, defect: dict[str, Any], primary_screen: str) -> dict[str, Any]:
        before_obj, after_obj = dict(defect.get("before") or {}), dict(defect.get("after") or {})
        merged_anns: list[dict[str, Any]] = []
        for raw_anns, side in (
            (defect.get("annotations"), "both"),
            (before_obj.get("annotations"), "before"),
            (after_obj.get("annotations"), "after"),
        ):
            if isinstance(raw_anns, list):
                merged_anns.extend(normalize_annotations(raw_anns, default_side=side))

        out: dict[str, Any] = {
            "defect_id": str(defect.get("defect_id") or ""),
            "title": str(defect.get("title") or defect.get("defect_id") or ""),
            "category": str(defect.get("category") or "static"), "severity": str(defect.get("severity") or "medium"),
            "status": str(defect.get("status") or "open"), "scene_screen": primary_screen, "step_index": 1,
            "node_ids": list(defect.get("node_ids") or []), "edge_ids": list(defect.get("edge_ids") or []),
            "behavior_ids": list(defect.get("behavior_ids") or []), "before": before_obj, "after": after_obj,
            "annotations": merged_anns, "what_changed": list(defect.get("what_changed") or []),
            "fix_summary": str(defect.get("fix_summary") or ""), "changed_files": list(defect.get("changed_files") or []),
            "round_id": defect.get("round_id"), "wave": defect.get("wave"),
        }
        if defect.get("source_frame"):
            out["source_reference"] = {"frame": str(defect["source_frame"]), "note": str(defect.get("source_note") or "")}
        return out

    @classmethod
    def _edge_display_title(cls, edge: dict[str, Any], to_screen: str) -> str:
        if edge.get("action"):
            return str(edge["action"])
        kind = str(edge.get("kind") or "ui_action")
        if kind == "launch":
            return f"Launch {to_screen.replace('_', ' ').title()}"
        if kind == "environment_change":
            delta = edge.get("delta") if isinstance(edge.get("delta"), dict) else {}
            summary = ", ".join(f"{k}={v}" for k, v in sorted(delta.items()))
            return f"Environment: {summary}" if summary else f"Environment change on {to_screen}"
        if kind == "dataset_change":
            return f"Dataset: {edge.get('dataset_id') or to_screen}"
        return str(edge.get("id") or to_screen)

    @classmethod
    def project_v2_session(cls, session_dir: str, raw_map: dict[str, Any]) -> dict[str, Any]:
        """Project `exploration_map.json` v2 + `defects.json` + `brief.json` into screen-collapsed report inputs."""
        session_abs = os.path.abspath(session_dir)
        brief = _load_optional_json(os.path.join(session_abs, "brief.json"))
        state = _load_optional_json(os.path.join(session_abs, "state.json"))
        defects_path = os.path.join(session_abs, "defects.json")
        defects = load_defects(defects_path) if os.path.isfile(defects_path) else []

        dest = brief.get("destination") or {}
        nodes_by_id: dict[str, dict[str, Any]] = {}
        screens_by_id: dict[str, dict[str, Any]] = {
            ENTRY_NODE_ID: {
                "screen_id": ENTRY_NODE_ID, "title": "Entry",
                "description": "Permanent virtual launch entry point.", "accessibility_summary": "", "sample_frame": None,
            }
        }
        for node in raw_map.get("nodes") or []:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            nid = str(node["id"])
            nodes_by_id[nid] = node
            if nid != ENTRY_NODE_ID:
                screen = str(node.get("screen") or nid)
                default_title = screen.replace("_", " ").replace("-", " ").title()
                screens_by_id.setdefault(screen, {
                    "screen_id": screen, "title": str(node.get("title") or default_title),
                    "description": "", "accessibility_summary": "", "sample_frame": None,
                })

        edges = [e for e in (raw_map.get("edges") or []) if isinstance(e, dict) and e.get("id")]
        edge_by_id = {str(e["id"]): e for e in edges}
        incoming_edge_by_node: dict[str, str] = {}
        for edge in edges:
            to_nid = str(edge.get("to") or "")
            if to_nid:
                incoming_edge_by_node.setdefault(to_nid, str(edge["id"]))

        defects_by_edge: dict[str, list[dict[str, Any]]] = {}
        fallback_eid = str(edges[0]["id"]) if edges else ""
        for defect in defects:
            d_edges = [str(eid) for eid in (defect.get("edge_ids") or []) if str(eid) in edge_by_id]
            d_nodes = [str(nid) for nid in (defect.get("node_ids") or []) if str(nid) in nodes_by_id]
            if d_edges:
                target_eid = d_edges[0]
            else:
                target_eid = next((incoming_edge_by_node[n] for n in d_nodes if n in incoming_edge_by_node), fallback_eid)

            if d_nodes:
                screen_nid = d_nodes[0]
            elif target_eid in edge_by_id:
                screen_nid = str(edge_by_id[target_eid].get("to") or "")
            else:
                screen_nid = ""
            primary_screen = str((nodes_by_id.get(screen_nid) or {}).get("screen") or "")
            if target_eid:
                defects_by_edge.setdefault(target_eid, []).append(
                    cls._normalize_defect_for_report(defect, primary_screen)
                )

        def _screen_of(nid: str) -> str:
            return ENTRY_NODE_ID if nid == ENTRY_NODE_ID else str((nodes_by_id.get(nid) or {}).get("screen") or nid)

        projected_paths: list[dict[str, Any]] = []
        for edge in edges:
            eid = str(edge["id"])
            from_screen = _screen_of(str(edge.get("from") or ENTRY_NODE_ID))
            to_screen = _screen_of(str(edge.get("to") or ENTRY_NODE_ID))
            to_node = nodes_by_id.get(str(edge.get("to") or ENTRY_NODE_ID)) or {}
            title = cls._edge_display_title(edge, to_screen)
            conditions = dict(to_node.get("environment") or {})
            if to_node.get("dataset_id"):
                conditions["dataset_id"] = to_node["dataset_id"]
            surface = edge.get("surface") if isinstance(edge.get("surface"), dict) else {}
            projected_paths.append({
                "path_id": eid, "title": title, "priority": "P0" if edge.get("kind") == "launch" else "P1",
                "status": str(edge.get("status") or "pending"), "entry_screen": from_screen, "focus_screen": to_screen,
                "direct_entry": False, "discovery_source": str(surface.get("kind") or edge.get("kind") or "accessibility"),
                "conditions": conditions, "tags": [str(edge.get("kind") or "ui_action")],
                "steps": [{
                    "step_index": 1, "from_screen": from_screen, "to_screen": to_screen, "action": title,
                    "accessibility_target": str(surface.get("target") or ""), "expected_outcome": "",
                }],
                "baseline": cls._capture_to_snapshot(edge.get("initial_capture")),
                "final": cls._capture_to_snapshot(edge.get("final_capture")),
                "source_reference": cls._capture_to_snapshot(edge.get("source_capture")),
                "defects": defects_by_edge.get(eid, []),
            })

        return {
            "session_id": os.path.basename(session_abs),
            "app_name": str(dest.get("name") or dest.get("target") or state.get("app_name") or "Application"),
            "platform": str(dest.get("platform") or state.get("platform") or ""),
            "root_screen": ENTRY_NODE_ID,
            "discovery_sources": ["accessibility_tree", "responder_chain", "environment"],
            "screens": list(screens_by_id.values()),
            "paths": projected_paths,
            "rounds": list(state.get("rounds") or []),
        }

    @classmethod
    def tarjan_sccs(cls, nodes: list[str], adj: dict[str, list[str]]) -> list[list[str]]:
        """Compute strongly connected components deterministically in Tarjan order."""
        node_set, idx_counter = set(nodes), 0
        indices: dict[str, int] = {}
        lowlink: dict[str, int] = {}
        stack: list[str] = []
        on_stack: set[str] = set()
        sccs: list[list[str]] = []

        def strongconnect(v: str) -> None:
            nonlocal idx_counter
            indices[v] = lowlink[v] = idx_counter
            idx_counter += 1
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

    @classmethod
    def _collect_topology(cls, screens: list[dict[str, Any]], paths: list[dict[str, Any]]) -> dict[str, Any]:
        screen_meta: dict[str, dict[str, Any]] = {}
        appearance_order: list[str] = []

        def ensure_screen(sid: str, title: str | None = None) -> None:
            if not sid:
                return
            if sid not in screen_meta:
                screen_meta[sid] = {"screen_id": sid, "title": title or sid}
                appearance_order.append(sid)
            elif title and screen_meta[sid]["title"] == sid:
                screen_meta[sid]["title"] = title

        for screen in screens:
            ensure_screen(str(screen.get("screen_id") or ""), str(screen.get("title") or screen.get("screen_id") or ""))

        defect_counts: dict[str, int] = {}
        topo_map: dict[tuple[str, str], dict[str, Any]] = {}
        topo_order: list[tuple[str, str]] = []
        self_loop_map: dict[str, dict[str, Any]] = {}
        direct_entry_paths: dict[str, list[str]] = {}
        direct_entry_order: list[str] = []

        for path_obj in paths:
            pid = str(path_obj.get("path_id") or "")
            entry = str(path_obj.get("entry_screen") or "")
            focus = str(path_obj.get("focus_screen") or "")
            ensure_screen(entry)
            if path_obj.get("direct_entry") and entry:
                if entry not in direct_entry_paths:
                    direct_entry_paths[entry] = []
                    direct_entry_order.append(entry)
                if pid and pid not in direct_entry_paths[entry]:
                    direct_entry_paths[entry].append(pid)

            for step in path_obj.get("steps") or []:
                u, v = str(step.get("from_screen") or ""), str(step.get("to_screen") or "")
                act = str(step.get("action") or step.get("accessibility_target") or "navigate")
                ensure_screen(u)
                ensure_screen(v)
                if not u or not v:
                    continue
                if u == v:
                    bucket = self_loop_map.setdefault(u, {"from": u, "to": u, "path_ids": [], "actions": []})
                else:
                    if (u, v) not in topo_order:
                        topo_order.append((u, v))
                    bucket = topo_map.setdefault(
                        (u, v), {"from": u, "to": v, "edge_kind": "transition", "path_ids": [], "actions": []}
                    )
                if pid and pid not in bucket["path_ids"]:
                    bucket["path_ids"].append(pid)
                if act and act not in bucket["actions"]:
                    bucket["actions"].append(act)

            for defect in path_obj.get("defects") or []:
                sc = str(defect.get("scene_screen") or "").strip()
                if sc in screen_meta:
                    target_sc = sc
                elif focus in screen_meta:
                    target_sc = focus
                else:
                    target_sc = entry
                if target_sc in screen_meta:
                    defect_counts[target_sc] = defect_counts.get(target_sc, 0) + 1

        return {
            "screen_meta": screen_meta, "appearance_order": appearance_order, "defect_counts": defect_counts,
            "topo_map": topo_map, "topo_order": topo_order, "self_loop_map": self_loop_map,
            "direct_entry_paths": direct_entry_paths, "direct_entry_order": direct_entry_order,
        }

    @classmethod
    def _attach_direct_entry_edges(
        cls, *, effective_root: str, appearance_order: list[str],
        topo_map: dict[tuple[str, str], dict[str, Any]], topo_order: list[tuple[str, str]],
        direct_entry_paths: dict[str, list[str]], direct_entry_order: list[str],
    ) -> list[tuple[str, str]]:
        solid_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
        for u, v in topo_order:
            solid_adj[u].append(v)

        solid_reachable, queue = {effective_root}, [effective_root]
        while queue:
            for nxt in solid_adj[queue.pop(0)]:
                if nxt not in solid_reachable:
                    solid_reachable.add(nxt)
                    queue.append(nxt)

        direct_order: list[tuple[str, str]] = []
        non_solid = [sid for sid in appearance_order if sid not in solid_reachable]
        if not non_solid:
            return direct_order

        sccs = cls.tarjan_sccs(non_solid, solid_adj)
        comp_of = {sid: cid for cid, comp in enumerate(sccs) for sid in comp}
        comp_indeg = {cid: 0 for cid in range(len(sccs))}
        non_solid_set = set(non_solid)
        for u, v in topo_order:
            if u in non_solid_set and v in non_solid_set and comp_of[u] != comp_of[v]:
                comp_indeg[comp_of[v]] += 1

        app_rank_map = {sid: i for i, sid in enumerate(appearance_order)}
        direct_rank_map = {sid: i for i, sid in enumerate(direct_entry_order)}
        for cid, comp in enumerate(sccs):
            if comp_indeg[cid] != 0:
                continue
            direct_candidates = [sid for sid in comp if sid in direct_entry_paths]
            if direct_candidates:
                target_sid = min(direct_candidates, key=lambda sid: direct_rank_map[sid])
            else:
                target_sid = min(comp, key=lambda sid: app_rank_map[sid])
            pair = (effective_root, target_sid)
            if pair not in topo_map:
                topo_map[pair] = {
                    "from": effective_root, "to": target_sid, "edge_kind": "direct_entry",
                    "path_ids": list(direct_entry_paths.get(target_sid) or []),
                    "actions": ["Direct entry (skipped launch flow)"],
                }
                direct_order.append(pair)
        return direct_order

    @classmethod
    def _break_cycles_and_assign_layers(
        cls, *, effective_root: str, appearance_order: list[str],
        screen_meta: dict[str, dict[str, Any]], paths: list[dict[str, Any]],
        all_edge_pairs: list[tuple[str, str]],
    ) -> tuple[list[tuple[str, str, tuple[str, str], bool]], dict[str, int]]:
        raw_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
        raw_indeg: dict[str, int] = {sid: 0 for sid in appearance_order}
        for u, v in all_edge_pairs:
            raw_adj[u].append(v)
            raw_indeg[v] += 1

        dfs_seeds = [effective_root]
        for cand in (
            *[sid for sid in appearance_order if raw_indeg[sid] == 0],
            *[str(p.get("entry_screen") or "") for p in paths],
            *appearance_order,
        ):
            if cand and cand in screen_meta and cand not in dfs_seeds:
                dfs_seeds.append(cand)

        color = {sid: 0 for sid in appearance_order}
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
            is_rev = pair in reversed_pairs
            du, dv = (pair[1], pair[0]) if is_rev else pair
            if du != dv:
                dag_edges.append((du, dv, pair, is_rev))
                if dv not in dag_succs[du]:
                    dag_succs[du].append(dv)
                    dag_preds[dv].append(du)

        indeg = {sid: len(dag_preds[sid]) for sid in appearance_order}
        topo_seq: list[str] = []
        zero_q = [sid for sid in dfs_seeds if indeg[sid] == 0]
        while zero_q:
            u = zero_q.pop(0)
            topo_seq.append(u)
            for v in dag_succs[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    zero_q.append(v)

        layer_of = {sid: 0 for sid in appearance_order}
        for u in topo_seq:
            for v in dag_succs[u]:
                layer_of[v] = max(layer_of[v], layer_of[u] + 1)
        for u in reversed(topo_seq):
            if u != effective_root and not dag_preds[u] and dag_succs[u]:
                layer_of[u] = max(layer_of[u], min(layer_of[c] for c in dag_succs[u]) - 1)

        min_layer = min(layer_of.values())
        if min_layer != 0:
            for sid in layer_of:
                layer_of[sid] -= min_layer
        return (dag_edges, layer_of)

    @classmethod
    def _order_layers_and_place_nodes(
        cls, *, appearance_order: list[str],
        dag_edges: list[tuple[str, str, tuple[str, str], bool]], layer_of: dict[str, int],
    ) -> tuple[dict[int, list[str]], set[str], list[dict[str, Any]], dict[str, tuple[float, float]], int, int]:
        max_layer = max(layer_of.values())
        layer_items: dict[int, list[str]] = {layer: [] for layer in range(max_layer + 1)}
        for sid in appearance_order:
            layer_items[layer_of[sid]].append(sid)

        is_virtual: set[str] = set()
        edge_chains: list[dict[str, Any]] = []
        seg_next: dict[str, list[str]] = {sid: [] for sid in appearance_order}
        seg_prev: dict[str, list[str]] = {sid: [] for sid in appearance_order}

        for edge_idx, (du, dv, orig_pair, is_rev) in enumerate(dag_edges):
            lu, lv = layer_of[du], layer_of[dv]
            if lv <= lu:
                raise AssertionError(f"DAG edge {du} -> {dv} violated topological layer order ({lu} -> {lv})")
            chain = [du]
            for layer in range(lu + 1, lv):
                vid = f"__v_{edge_idx}_{layer}"
                is_virtual.add(vid)
                layer_of[vid] = layer
                layer_items[layer].append(vid)
                seg_next[vid], seg_prev[vid] = [], []
                chain.append(vid)
            chain.append(dv)
            for a, b in zip(chain, chain[1:]):
                seg_next[a].append(b)
                seg_prev[b].append(a)
            edge_chains.append({"orig": orig_pair, "reversed": is_rev, "chain": chain})

        for _ in range(6):
            for layer_range, neighbor_offset, adj_map in (
                (range(1, max_layer + 1), -1, seg_prev),
                (range(max_layer - 1, -1, -1), 1, seg_next),
            ):
                for layer in layer_range:
                    nbr_pos = {nid: idx for idx, nid in enumerate(layer_items[layer + neighbor_offset])}
                    cur_pos = {nid: idx for idx, nid in enumerate(layer_items[layer])}

                    def _barycenter_key(nid: str) -> tuple[float, int, int]:
                        nbrs = [nbr_pos[n] for n in adj_map.get(nid, []) if n in nbr_pos]
                        bary = (sum(nbrs) / len(nbrs)) if nbrs else float(cur_pos[nid])
                        return (bary, 1 if nid in is_virtual else 0, cur_pos[nid])

                    layer_items[layer].sort(key=_barycenter_key)

        col_step, row_step = cls.NODE_W + cls.COL_GAP, cls.NODE_H + cls.ROW_GAP
        canvas_w = max(560, (max_layer + 1) * cls.NODE_W + max(0, max_layer) * cls.COL_GAP + 2 * cls.PAD_X)
        canvas_h = max(240, max(len(items) for items in layer_items.values()) * row_step - cls.ROW_GAP + 2 * cls.PAD_Y)

        coords: dict[str, tuple[float, float]] = {}
        for layer in range(max_layer + 1):
            items = layer_items[layer]
            col_height = len(items) * row_step - (cls.ROW_GAP if items else 0)
            start_y = max(float(cls.PAD_Y), (canvas_h - col_height) / 2.0)
            x = float(cls.PAD_X + layer * col_step)
            for idx, nid in enumerate(items):
                coords[nid] = (x, start_y + idx * row_step)

        for layer in range(1, max_layer + 1):
            items = layer_items[layer]
            if not items:
                continue
            x = coords[items[0]][0]
            desired: list[float] = []
            for nid in items:
                preds = seg_prev.get(nid, [])
                if len(preds) == 1 and len(seg_next.get(preds[0], [])) == 1:
                    desired.append(coords[preds[0]][1])
                else:
                    desired.append(coords[nid][1])

            for idx in range(1, len(desired)):
                desired[idx] = max(desired[idx], desired[idx - 1] + row_step)

            max_allowed = canvas_h - cls.PAD_Y - cls.NODE_H
            if desired[-1] > max_allowed:
                shift = desired[-1] - max_allowed
                desired = [y - shift for y in desired]
                for idx in range(len(desired) - 2, -1, -1):
                    desired[idx] = min(desired[idx], desired[idx + 1] - row_step)

            for idx, nid in enumerate(items):
                y_val = max(float(cls.PAD_Y), desired[idx])
                if idx > 0:
                    y_val = max(y_val, coords[items[idx - 1]][1] + row_step)
                coords[nid] = (x, y_val)

        canvas_h = max(canvas_h, int(round(max(coords[nid][1] + cls.NODE_H for nid in coords) + cls.PAD_Y)))
        return (layer_items, is_virtual, edge_chains, coords, int(round(canvas_w)), int(round(canvas_h)))

    @classmethod
    def _ranked_path_ids(cls, screen_id: str, paths: list[dict[str, Any]]) -> list[str]:
        candidates: list[tuple[tuple[int, int, int, int, int], str]] = []
        for p_idx, path_obj in enumerate(paths):
            pid = str(path_obj.get("path_id") or "")
            if not pid:
                continue
            entry, focus = str(path_obj.get("entry_screen") or ""), str(path_obj.get("focus_screen") or "")
            steps = list(path_obj.get("steps") or [])
            touches = any(
                str(st.get("from_screen") or "") == screen_id or str(st.get("to_screen") or "") == screen_id
                for st in steps
            )
            has_def = any(
                (str(d.get("scene_screen") or "").strip() or (focus or entry)) == screen_id
                for d in (path_obj.get("defects") or [])
            )
            if entry == screen_id or focus == screen_id or touches or has_def:
                last_to = str(steps[-1].get("to_screen") or "") if steps else ""
                rank = (
                    0 if has_def else 1, 0 if focus == screen_id else 1,
                    0 if last_to == screen_id else 1, 0 if entry == screen_id else 1, p_idx,
                )
                candidates.append((rank, pid))
        return [pid for _, pid in sorted(candidates, key=lambda item: item[0])]

    @classmethod
    def compute_layout(
        cls, screens: list[dict[str, Any]], paths: list[dict[str, Any]], root_screen: str | None = None
    ) -> dict[str, Any]:
        """Compute a 4-stage Sugiyama layered directed graph layout anchored at `root_screen`."""
        topo = cls._collect_topology(screens, paths)
        screen_meta, appearance_order = topo["screen_meta"], topo["appearance_order"]
        if not appearance_order:
            return {"nodes": [], "edges": [], "width": 560, "height": 240}

        resolved_root = str(root_screen or "").strip()
        if resolved_root in screen_meta:
            effective_root = resolved_root
        elif paths and str(paths[0].get("entry_screen") or "") in screen_meta:
            effective_root = str(paths[0]["entry_screen"])
        else:
            effective_root = appearance_order[0]

        topo_map, topo_order = topo["topo_map"], topo["topo_order"]
        direct_order = cls._attach_direct_entry_edges(
            effective_root=effective_root, appearance_order=appearance_order, topo_map=topo_map,
            topo_order=topo_order, direct_entry_paths=topo["direct_entry_paths"],
            direct_entry_order=topo["direct_entry_order"],
        )
        dag_edges, layer_of = cls._break_cycles_and_assign_layers(
            effective_root=effective_root, appearance_order=appearance_order, screen_meta=screen_meta,
            paths=paths, all_edge_pairs=topo_order + direct_order,
        )
        layer_items, is_virtual, edge_chains, coords, canvas_w, canvas_h = cls._order_layers_and_place_nodes(
            appearance_order=appearance_order, dag_edges=dag_edges, layer_of=layer_of
        )

        defect_counts = topo["defect_counts"]
        nodes_out = [
            {
                "screen_id": nid, "title": str(screen_meta[nid]["title"] or nid), "layer": layer,
                "x": round(coords[nid][0], 1), "y": round(coords[nid][1], 1), "w": cls.NODE_W, "h": cls.NODE_H,
                "is_root": nid == effective_root, "defect_count": defect_counts.get(nid, 0),
                "path_ids": cls._ranked_path_ids(nid, paths),
            }
            for layer in range(max(layer_items) + 1)
            for nid in layer_items[layer]
            if nid not in is_virtual
        ]

        edges_out: list[dict[str, Any]] = []
        for item in edge_chains:
            orig_u, orig_v = item["orig"]
            info, is_rev = topo_map[(orig_u, orig_v)], bool(item["reversed"])
            chain = list(reversed(item["chain"])) if is_rev else item["chain"]
            if is_rev:
                ux, uy = coords[orig_u]
                vx, vy = coords[orig_v]
                y_arch = max(18.0, min(uy, vy) - 34.0)
                points = [
                    [round(ux + cls.NODE_W * 0.5, 1), round(uy, 1)],
                    [round(ux + cls.NODE_W * 0.5, 1), round(y_arch, 1)],
                    [round(vx + cls.NODE_W * 0.5, 1), round(y_arch, 1)],
                    [round(vx + cls.NODE_W * 0.5, 1), round(vy, 1)],
                ]
            else:
                points = []
                last_idx = len(chain) - 1
                for idx, nid in enumerate(chain):
                    if idx == 0:
                        x_offset = float(cls.NODE_W)
                    elif idx == last_idx:
                        x_offset = 0.0
                    else:
                        x_offset = cls.NODE_W * 0.5
                    points.append([round(coords[nid][0] + x_offset, 1), round(coords[nid][1] + cls.NODE_H * 0.5, 1)])
            edges_out.append({
                "from": orig_u, "to": orig_v, "edge_kind": str(info.get("edge_kind") or "transition"),
                "path_ids": list(info["path_ids"]), "action": info["actions"][0] if info["actions"] else "navigate",
                "reversed": is_rev, "points": points,
            })

        for u in appearance_order:
            loop = topo["self_loop_map"].get(u)
            if not loop:
                continue
            ux, uy = coords[u]
            y_top = round(max(12.0, uy - 26.0), 1)
            edges_out.append({
                "from": u, "to": u, "edge_kind": "self_loop", "path_ids": list(loop["path_ids"]),
                "action": loop["actions"][0] if loop["actions"] else "inspect", "reversed": True,
                "points": [
                    [round(ux + cls.NODE_W * 0.72, 1), round(uy, 1)],
                    [round(ux + cls.NODE_W * 0.85, 1), y_top],
                    [round(ux + cls.NODE_W * 0.28, 1), y_top],
                    [round(ux + cls.NODE_W * 0.28, 1), round(uy, 1)],
                ],
            })

        return {"nodes": nodes_out, "edges": edges_out, "width": canvas_w, "height": canvas_h}


class ReportBuilder:
    """Aggregates session artifacts, media, rounds, and divergences into offline HTML/Markdown reports."""

    def __init__(
        self, session_dir: str, *, map_path: str | None = None, out_dir: str | None = None,
        latest_pointer: str | None = None, stitch_videos: bool = True, include_raw_instructions: bool = False,
    ) -> None:
        self.session_dir = os.path.abspath(session_dir)
        self.map_path = os.path.abspath(map_path) if map_path else os.path.join(self.session_dir, "exploration_map.json")
        self.out_dir = os.path.abspath(out_dir) if out_dir else os.path.join(self.session_dir, "report")
        self.latest_pointer = latest_pointer
        self.stitch_videos = stitch_videos
        self.include_raw_instructions = include_raw_instructions
        self.repo_root = find_repo_root(self.session_dir)

    @classmethod
    def _make_round_entry(
        cls, rid: str, r_idx: int, label: str, *, wave: int | None = None, commit: str = "",
        status: str = "passed", duration_sec: float | None = None, recorded_at: str = "", notes: str = "",
        path_ids: list[str] | None = None, primary_path_id: str = "", defect_keys: list[str] | None = None,
        defects_fixed: int = 0, run_dirs: list[str] | None = None,
    ) -> dict[str, Any]:
        d_keys = list(defect_keys or [])
        return {
            "round_id": rid, "round_index": r_idx, "label": label, "wave": wave, "commit": commit, "status": status,
            "duration_sec": duration_sec, "recorded_at": recorded_at, "notes": notes, "path_ids": list(path_ids or []),
            "primary_path_id": primary_path_id, "defect_ids": [k.split("::", 1)[1] for k in d_keys if "::" in k],
            "defect_keys": d_keys, "defects_total": len(d_keys), "defects_fixed": defects_fixed,
            "refined": len(d_keys) > 0, "run_dirs": list(run_dirs or []),
        }

    @classmethod
    def _merge_round_record(
        cls, rec: dict[str, Any], src: dict[str, Any], known_pids: set[str], *, from_map: bool
    ) -> None:
        if from_map and isinstance(src.get("round_index"), int) and src["round_index"] > 0:
            rec["round_index"] = src["round_index"]
        if isinstance(src.get("wave"), int) and src["wave"] > 0:
            rec["wave"] = src["wave"]
        if not from_map or src.get("status"):
            rec["status"] = _ROUND_STATUS_MAP.get(str(src.get("status") or "").strip().lower(), "passed")

        if from_map:
            dur = src.get("duration_sec")
        elif src.get("total_duration_sec") is not None:
            dur = src.get("total_duration_sec")
        else:
            dur = src.get("duration_sec")
        if dur is not None and (not from_map or rec["duration_sec"] is None):
            with suppress(TypeError, ValueError):
                rec["duration_sec"] = round(float(dur), 2)

        for field in ("recorded_at", "notes"):
            if src.get(field) and (not from_map or not rec[field]):
                rec[field] = str(src[field]).strip()

        raw_path_refs = [src.get("path_id"), *(src.get("path_ids") or [])] if from_map else [src.get("path_id")]
        for raw_pid in raw_path_refs:
            pid = str(raw_pid or "").strip()
            if pid and pid in known_pids and pid not in rec["path_ids"]:
                rec["path_ids"].append(pid)

        for raw_did in src.get("defect_ids") or []:
            did = str(raw_did or "").strip()
            if did and did not in rec["defect_ids"]:
                rec["defect_ids"].append(did)

        tok_inputs = (src.get("run_dir"),) if from_map else (*(src.get("audited_frames") or []), src.get("run_dir"))
        for tok in _extract_run_tokens(*tok_inputs):
            if tok not in rec["run_tokens"]:
                rec["run_tokens"].append(tok)

    @classmethod
    def _build_synthetic_rounds_from_paths(
        cls, packaged_paths: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        enriched_paths = copy.deepcopy(packaged_paths)
        out_rounds: list[dict[str, Any]] = []
        for idx, pkg_p in enumerate(enriched_paths, start=1):
            rid, label = f"round_{idx:02d}", f"Round {idx}"
            d_keys: list[str] = []
            fixed_cnt = 0
            for pkg_d in pkg_p.get("defects") or []:
                pkg_d.update(round_id=rid, round_index=idx, round_label=label)
                d_keys.append(f"{pkg_p['path_id']}::{pkg_d['defect_id']}")
                if pkg_d.get("status") == "fixed":
                    fixed_cnt += 1
            raw_status = pkg_p.get("status")
            status = raw_status if raw_status in ("passed", "in_progress", "deferred") else "passed"
            out_rounds.append(
                cls._make_round_entry(
                    rid, idx, label, status=status, path_ids=[pkg_p["path_id"]],
                    primary_path_id=pkg_p["path_id"], defect_keys=d_keys, defects_fixed=fixed_cnt,
                )
            )
        return (enriched_paths, out_rounds, len(out_rounds) > 1)

    @classmethod
    def reconstruct_rounds_and_enrich(
        cls, session_dir: str, raw_map: dict[str, Any], packaged_paths: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """Reconstruct per-round metadata and return `(enriched_paths, rounds, rounds_explicit)` without mutating inputs."""
        enriched_paths = copy.deepcopy(packaged_paths)
        state_data = _load_optional_json(os.path.join(session_dir, "state.json"))
        wave_commits: dict[int, str] = {}
        round_to_wave: dict[str, int] = {}
        for w_entry in state_data.get("waves") or []:
            if not isinstance(w_entry, dict):
                continue
            w_num = w_entry.get("wave")
            if not isinstance(w_num, int) or w_num <= 0:
                continue
            wave_commits[w_num] = str(w_entry.get("commit") or "").strip()
            for rid in w_entry.get("rounds") or []:
                r_clean = str(rid or "").strip()
                if r_clean:
                    round_to_wave.setdefault(r_clean, w_num)

        known_pids = {p["path_id"] for p in enriched_paths}
        round_map: dict[str, dict[str, Any]] = {}

        def _ensure(rid: str) -> dict[str, Any]:
            return round_map.setdefault(rid, {
                "round_id": rid, "round_index": None, "wave": round_to_wave.get(rid), "status": "passed",
                "duration_sec": None, "recorded_at": "", "notes": "", "path_ids": [], "defect_ids": [], "run_tokens": [],
            })

        for source, from_map in ((state_data.get("rounds"), False), (raw_map.get("rounds"), True)):
            for entry in source or []:
                if isinstance(entry, dict):
                    rid = str(entry.get("round_id") or "").strip()
                    if rid:
                        cls._merge_round_record(_ensure(rid), entry, known_pids, from_map=from_map)

        raw_paths = raw_map.get("paths") or []
        for rp in raw_paths:
            if not isinstance(rp, dict):
                continue
            rpid = str(rp.get("path_id") or "").strip()
            for snap_key in ("baseline", "final"):
                snap = rp.get(snap_key)
                if isinstance(snap, dict):
                    rid = str(snap.get("round_id") or "").strip()
                    if rid and rpid in known_pids:
                        rec = _ensure(rid)
                        if rpid not in rec["path_ids"]:
                            rec["path_ids"].append(rpid)
            for rd in rp.get("defects") or []:
                if not isinstance(rd, dict):
                    continue
                rid = str(rd.get("round_id") or "").strip()
                if not rid:
                    continue
                rec = _ensure(rid)
                if isinstance(rd.get("wave"), int) and rd["wave"] > 0 and not rec["wave"]:
                    rec["wave"] = rd["wave"]
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)

        raw_path_by_id = {
            str(rp.get("path_id") or ""): rp for rp in raw_paths if isinstance(rp, dict) and rp.get("path_id")
        }
        pkg_path_by_id = {p["path_id"]: p for p in enriched_paths}

        if not round_map:
            distinct_runs: set[int] = set()
            for rp in raw_paths:
                if not isinstance(rp, dict):
                    continue
                for rd in rp.get("defects") or []:
                    if not isinstance(rd, dict):
                        continue
                    fields = [
                        (rd.get(sk) or {}).get(f)
                        for sk in ("after", "before") if isinstance(rd.get(sk), dict)
                        for f in ("frame", "video", "run_dir")
                    ]
                    tokens = _extract_run_tokens(*fields)
                    if tokens:
                        match = re.match(r"^run-([1-9][0-9]*)$", tokens[0])
                        if match:
                            distinct_runs.add(int(match.group(1)))
            if len(distinct_runs) >= 2:
                for idx, rnum in enumerate(sorted(distinct_runs), start=1):
                    rec = _ensure(f"round_{idx:02d}")
                    rec["round_index"] = idx
                    rec["run_tokens"].append(f"run-{rnum}")
            else:
                return cls._build_synthetic_rounds_from_paths(enriched_paths)

        round_list = list(round_map.values())
        for pos, rec in enumerate(round_list, start=1):
            if not rec["round_index"]:
                num_match = re.search(r"0*([1-9][0-9]*)$", rec["round_id"])
                rec["round_index"] = int(num_match.group(1)) if num_match else pos
            rec["_recorded_dt"] = _parse_iso_utc(rec.get("recorded_at"))
            rec["defect_keys"] = []

        dated_rounds = sorted([r for r in round_list if r["_recorded_dt"] is not None], key=lambda r: r["_recorded_dt"])
        for pkg_p in enriched_paths:
            pid = pkg_p["path_id"]
            raw_defects = {
                str(rd.get("defect_id") or ""): rd
                for rd in ((raw_path_by_id.get(pid) or {}).get("defects") or [])
                if isinstance(rd, dict) and rd.get("defect_id")
            }
            for pkg_d in pkg_p.get("defects") or []:
                did = pkg_d["defect_id"]
                chosen = cls._match_defect_to_round(
                    pid=pid, did=did, pkg_d=pkg_d, rd=raw_defects.get(did) or {},
                    round_map=round_map, round_list=round_list, dated_rounds=dated_rounds,
                )
                if chosen is not None:
                    d_key = f"{pid}::{did}"
                    if d_key not in chosen["defect_keys"]:
                        chosen["defect_keys"].append(d_key)
                    if pid not in chosen["path_ids"]:
                        chosen["path_ids"].append(pid)
                    pkg_d["round_id"] = chosen["round_id"]

        cls._backfill_round_paths(round_list, raw_path_by_id, enriched_paths)

        defect_lookup = {f"{p['path_id']}::{d['defect_id']}": d for p in enriched_paths for d in (p.get("defects") or [])}
        used_indices: set[int] = set()
        packaged_rounds: list[dict[str, Any]] = []
        for seq_num, rec in enumerate(round_list, start=1):
            cand_idx = int(rec["round_index"] or seq_num)
            r_idx = seq_num if cand_idx in used_indices else cand_idx
            used_indices.add(r_idx)
            label = f"Round {r_idx}"
            w_num = rec["wave"] if isinstance(rec.get("wave"), int) else None
            fixed_cnt = 0
            for d_key in rec["defect_keys"]:
                d_obj = defect_lookup.get(d_key)
                if d_obj is None:
                    continue
                d_obj.update(round_id=rec["round_id"], round_index=r_idx, round_label=label)
                if w_num is not None and d_obj.get("wave") is None:
                    d_obj["wave"] = w_num
                if d_obj.get("status") == "fixed":
                    fixed_cnt += 1

            if rec["path_ids"]:
                primary_pid = rec["path_ids"][0]
            elif enriched_paths:
                primary_pid = enriched_paths[0]["path_id"]
            else:
                primary_pid = ""
            packaged_rounds.append(
                cls._make_round_entry(
                    rec["round_id"], r_idx, label, wave=w_num,
                    commit=wave_commits.get(w_num, "") if w_num is not None else "",
                    status=rec["status"], duration_sec=rec["duration_sec"], recorded_at=rec["recorded_at"],
                    notes=rec["notes"], path_ids=rec["path_ids"],
                    primary_path_id=primary_pid if primary_pid in pkg_path_by_id else "",
                    defect_keys=rec["defect_keys"], defects_fixed=fixed_cnt, run_dirs=rec["run_tokens"],
                )
            )
        return (enriched_paths, packaged_rounds, True)

    @classmethod
    def reconstruct_rounds(
        cls, session_dir: str, raw_map: dict[str, Any], packaged_paths: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], bool]:
        """Reconstruct per-round isolated metadata across `state.json` and `exploration_map.json`."""
        _, packaged_rounds, rounds_explicit = cls.reconstruct_rounds_and_enrich(session_dir, raw_map, packaged_paths)
        return (packaged_rounds, rounds_explicit)

    @classmethod
    def _match_defect_to_round(
        cls, *, pid: str, did: str, pkg_d: dict[str, Any], rd: dict[str, Any],
        round_map: dict[str, dict[str, Any]], round_list: list[dict[str, Any]], dated_rounds: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        erid = str(rd.get("round_id") or pkg_d.get("round_id") or "").strip()
        if erid and erid in round_map:
            return round_map[erid]

        by_id_and_path = next(
            (c for c in round_list if did in c["defect_ids"] and (not c["path_ids"] or pid in c["path_ids"])), None
        )
        if by_id_and_path is not None:
            return by_id_and_path

        by_id = next((c for c in round_list if did in c["defect_ids"]), None)
        if by_id is not None:
            return by_id

        for side_key in ("after", "before"):
            sobj = rd.get(side_key) or {}
            tok_set = set(_extract_run_tokens(sobj.get("frame"), sobj.get("video"), sobj.get("run_dir")))
            if not tok_set:
                continue
            matches = [c for c in round_list if tok_set & set(c["run_tokens"])]
            if matches:
                return next((c for c in matches if pid in c["path_ids"]), matches[0])

        if dated_rounds:
            d_dt = _parse_iso_utc(rd.get("updated_at") or rd.get("created_at"))
            if d_dt is not None:
                tol = dt.timedelta(seconds=15)
                return next((c for c in dated_rounds if d_dt <= c["_recorded_dt"] + tol), dated_rounds[-1])

        return next((c for c in round_list if pid in c["path_ids"]), round_list[-1] if round_list else None)

    @classmethod
    def _backfill_round_paths(
        cls, round_list: list[dict[str, Any]], raw_path_by_id: dict[str, dict[str, Any]],
        packaged_paths: list[dict[str, Any]],
    ) -> None:
        for idx, rec in enumerate(round_list):
            if not rec["path_ids"] and rec["run_tokens"]:
                r_toks = set(rec["run_tokens"])
                for pid, rp in raw_path_by_id.items():
                    if pid in rec["path_ids"]:
                        continue
                    snap_values = [
                        (rp.get(sk) or {}).get(field) for sk in ("baseline", "final") for field in ("run_dir", "overview_frame")
                    ]
                    if r_toks & set(_extract_run_tokens(*snap_values)):
                        rec["path_ids"].append(pid)

            if not rec["path_ids"] and rec["notes"]:
                notes_low = rec["notes"].lower()
                for pkg_p in packaged_paths:
                    pid = pkg_p["path_id"]
                    if pid.lower() in notes_low and pid not in rec["path_ids"]:
                        rec["path_ids"].append(pid)

            if not rec["path_ids"] and rec["_recorded_dt"] is not None:
                prev_dt = round_list[idx - 1]["_recorded_dt"] if idx > 0 else None
                upper_dt = rec["_recorded_dt"] + dt.timedelta(seconds=15)
                for pid, rp in raw_path_by_id.items():
                    if pid in rec["path_ids"]:
                        continue
                    for sk in ("baseline", "final"):
                        sdt = _parse_iso_utc((rp.get(sk) or {}).get("recorded_at"))
                        if sdt is not None and sdt <= upper_dt and (prev_dt is None or sdt > prev_dt):
                            rec["path_ids"].append(pid)
                            break

            if not rec["path_ids"] and len(packaged_paths) == 1:
                rec["path_ids"].append(packaged_paths[0]["path_id"])

    @classmethod
    def _load_baseline_divergences(
        cls, session_dir: str, brief: dict[str, Any] | None, repo_root: str
    ) -> list[dict[str, Any]]:
        """Load divergences from the first existing baseline candidate without falling through."""
        candidates: list[str] = []
        ref = str(_load_optional_json(os.path.join(session_dir, "manifest.json")).get("baseline_ref") or "").strip()
        if ref:
            candidates.append(ref if os.path.isabs(ref) else os.path.join(repo_root, ref))

        if isinstance(brief, dict):
            dest = brief.get("destination") or {}
            proj = str(dest.get("project_path") or "")
            tgt = str(dest.get("target") or dest.get("name") or "")
            plat = str(dest.get("platform") or "")
            if proj and tgt and plat:
                candidates.append(resolve_baseline_path(proj, tgt, plat))

        for cand in candidates:
            if os.path.isfile(cand):
                return [d for d in (load_json(cand).get("divergences") or []) if isinstance(d, dict)]
        return []

    @classmethod
    def package_source_context(
        cls, *, session_dir: str, raw_map: dict[str, Any], packaged_paths: list[dict[str, Any]],
        repo_root: str, out_dir: str, include_raw_instructions: bool = False,
    ) -> dict[str, Any] | None:
        """Package source reference frames, observed behaviors, and committed baseline divergences."""
        brief_path, behaviors_path = os.path.join(session_dir, "brief.json"), os.path.join(session_dir, "behaviors.json")
        brief = load_json(brief_path) if os.path.isfile(brief_path) else None
        beh_summary = summarize_behaviors(behaviors_path)
        beh_items = list(_load_optional_json(behaviors_path).get("behaviors") or [])
        divergences = cls._load_baseline_divergences(session_dir, brief, repo_root)

        raw_paths_by_id = {
            str(p.get("path_id")): p for p in (raw_map.get("paths") or []) if isinstance(p, dict) and p.get("path_id")
        }
        any_source_media = False

        def _attach(target: dict[str, Any], snap: Any, key: str, dst_dir: str) -> None:
            nonlocal any_source_media
            if not isinstance(snap, dict) or not snap.get(key):
                return
            src_abs = MediaPackager.resolve_media_path(str(snap[key]), session_dir, repo_root)
            copied = MediaPackager.copy_image_asset(src_abs, dst_dir, "source_reference", require_real=True)
            rel = _rel_path(copied, out_dir)
            if rel:
                target["source_reference"] = {"frame_rel": rel, "note": str(snap.get("note") or "")}
                any_source_media = True

        for pkg_p in packaged_paths:
            pid = pkg_p["path_id"]
            raw_p = raw_paths_by_id.get(pid) or {}
            _attach(pkg_p, raw_p.get("source_reference"), "overview_frame", os.path.join(out_dir, "media", pid))
            raw_defs = {
                str(d.get("defect_id")): d for d in (raw_p.get("defects") or []) if isinstance(d, dict) and d.get("defect_id")
            }
            for pkg_d in pkg_p.get("defects") or []:
                raw_def = raw_defs.get(pkg_d["defect_id"]) or {}
                _attach(pkg_d, raw_def.get("source_reference"), "frame", os.path.join(out_dir, "media", pid, pkg_d["defect_id"]))

        source, destination = (brief or {}).get("source") or {}, (brief or {}).get("destination") or {}
        is_paired_proto = bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype")
        has_behaviors = bool(beh_summary and beh_summary.get("total", 0) > 0)
        if not (is_paired_proto or has_behaviors or divergences or any_source_media):
            return None

        source_label = sanitize_display_label("Prototype" if source.get("kind") == "prototype" else "Source Product", "Prototype")
        app_label = sanitize_display_label(destination.get("name") or destination.get("target") or raw_map.get("app_name") or "App", "App")
        if isinstance(beh_summary, dict):
            beh_summary = {**beh_summary, "source_label": source_label, "app_label": app_label}

        raw_instructions = [
            str(i.get("quote")) for i in ((brief or {}).get("instructions") or [])
            if isinstance(i, dict) and str(i.get("quote") or "").strip()
        ]
        publish_quotes = bool(include_raw_instructions or (brief or {}).get("publish_raw_instructions"))
        guidelines = [
            {k: str(g.get(k) or "") for k in ("title", "url", "platform", "version", "retrieved_at")}
            for g in ((brief or {}).get("guidelines") or []) if isinstance(g, dict)
        ]
        return {
            "source_label": source_label, "app_label": app_label, "source_sha256": source.get("sha256"),
            "instruction_count": len(raw_instructions), "instructions": raw_instructions if publish_quotes else [],
            "guidelines": guidelines,
            "completion_status": str(evaluate_session_completion(session_dir).get("completion_status") or "in_progress"),
            "behavior_summary": beh_summary, "behaviors": beh_items, "divergences": divergences,
        }

    @classmethod
    def render_markdown_sections(cls, model: dict[str, Any]) -> str:
        """Render Markdown summary blocks for source alignment, behaviors, and back-port items."""
        ctx = model.get("source_context")
        if not isinstance(ctx, dict):
            return ""
        src_lbl = sanitize_display_label(ctx.get("source_label"), "Prototype")
        app_lbl = sanitize_display_label(ctx.get("app_label"), "App")
        badge = {"complete": "COMPLETE", "in_progress": "IN PROGRESS"}.get(
            str(ctx.get("completion_status") or "incomplete"), "INCOMPLETE"
        )
        lines = ["", f"## {src_lbl} Alignment & Observed Behaviors", "", f"- **Session Completion Status:** `{badge}`"]
        if ctx.get("source_sha256"):
            lines.append(f"- **Locked {src_lbl} SHA-256:** `{ctx['source_sha256'][:16]}…`")

        beh_sum = ctx.get("behavior_summary")
        if isinstance(beh_sum, dict) and beh_sum.get("total", 0) > 0:
            lines.append(
                f"- **Observed Behaviors Implemented:** {beh_sum['implemented_count']} / {beh_sum['total']} "
                f"({beh_sum['remaining_count']} remaining)"
            )
            ja = beh_sum.get("judge_agreement") or {}
            if ja.get("agreement_rate") is not None:
                pct = round(float(ja["agreement_rate"]) * 100.0, 1)
                lines.append(f"- **Two-Judge Agreement:** {pct}% ({ja['initial_agreements']}/{ja['judged_with_two_judges']})")

        if ctx.get("instructions"):
            lines.append("- **Instructions (verbatim):**")
            lines.extend(f'  - "{quote}"' for quote in ctx["instructions"])
        elif ctx.get("instruction_count"):
            lines.append(
                f"- **Recorded User Instructions:** {ctx['instruction_count']} entry(s) stored in `brief.json` "
                "(omitted from network report by default)"
            )

        behaviors = ctx.get("behaviors") or []
        if behaviors:
            lines.extend([
                "",
                f"| Behavior | Given / When | Observed in {escape_markdown_cell(src_lbl)} | Observed in {escape_markdown_cell(app_lbl)} | Status |",
                "| --- | --- | --- | --- | --- |",
            ])
            for beh in behaviors:
                if not isinstance(beh, dict):
                    continue
                app_obs = ((beh.get("app_observation") or {}).get("then_app")) or "—"
                gw = f"Given {beh.get('given', '')} When {beh.get('when', '')}"
                t_cell = f"{escape_markdown_cell(beh.get('title', beh.get('behavior_id')))} (`{escape_markdown_cell(beh.get('behavior_id'))}`)"
                lines.append(
                    f"| {t_cell} | {escape_markdown_cell(gw)} | {escape_markdown_cell(beh.get('then_source', ''))} "
                    f"| {escape_markdown_cell(app_obs)} | `{escape_markdown_cell(beh.get('status', 'pending'))}` |"
                )

        divergences = ctx.get("divergences") or []
        if divergences:
            lines.extend(["", f"### App-Only Fixes & {src_lbl} Back-Port List", ""])
            for div in divergences:
                edge_part = f" (`{div['edge_id']}`)" if div.get("edge_id") else ""
                lines.append(
                    f"- **`{div.get('divergence_id')}`**{edge_part}: {div.get('summary')} — "
                    f"**Back-port:** {div.get('backport_suggestion')}"
                )
        lines.append("")
        return "\n".join(lines)

    @classmethod
    def render_defect_three_way_table(cls, defect: dict[str, Any], source_label: str) -> list[str] | None:
        """Return 3-column Markdown table lines when a defect includes a source reference frame."""
        src_ref = defect.get("source_reference")
        if not isinstance(src_ref, dict) or not src_ref.get("frame_rel"):
            return None
        clean_lbl = escape_markdown_cell(sanitize_display_label(source_label, "Prototype"))
        b_cell = f"![App Before]({defect['before']['frame_rel']})" if defect["before"]["frame_rel"] else "_No frame_"
        a_cell = f"![App After]({defect['after']['frame_rel']})" if defect["after"]["frame_rel"] else "_No frame_"
        return ["", f"| {clean_lbl} | App Before | App After |", "| --- | --- | --- |", f"| ![{clean_lbl}]({src_ref['frame_rel']}) | {b_cell} | {a_cell} |"]

    @classmethod
    def inject_source_html(cls, html_text: str, model: dict[str, Any]) -> str:
        """Inject static `source_alignment.{css,js}` + sanitized `source_context` JSON when present."""
        ctx = model.get("source_context")
        if not isinstance(ctx, dict):
            return html_text
        sanitized_ctx = {
            **ctx,
            "source_label": sanitize_display_label(ctx.get("source_label"), "Prototype"),
            "app_label": sanitize_display_label(ctx.get("app_label"), "App"),
        }
        ctx_json = json.dumps(sanitized_ctx).replace("</", "<\\/")
        css, js = _read_template("source_alignment.css"), _read_template("source_alignment.js")
        snippet = (
            f'\n<style id="ar-source-context-style">\n{css}\n</style>\n'
            f'<script id="ar-source-context-script">\nwindow.__AUTO_REFINE_SOURCE_CTX__ = {ctx_json};\n{js}\n</script>\n'
        )
        return html_text.replace("</body>", snippet + "</body>", 1) if "</body>" in html_text else html_text + snippet

    @classmethod
    def render_summary_markdown(cls, model: dict[str, Any]) -> str:
        stats = model["stats"]
        app_title = sanitize_display_label(model.get("app_name") or "Application", "Application")
        lines = [f"# {app_title} — Before / After Comparison Summary", "", f"- **Session:** `{model.get('session_id') or ''}`"]
        if model.get("platform"):
            lines.append(f"- **Platform:** {model['platform']}")
        if model.get("root_screen"):
            lines.append(f"- **Root Screen:** `{model['root_screen']}`")
        lines.extend([
            "- **Interactive Offline Report:** [index.html](index.html)",
            f"- **Exploration Path Coverage:** {stats['paths_passed']} / {stats['paths_total']} passed ({stats['screens_total']} screens mapped)",
            f"- **Resolved Issues:** {stats['defects_fixed']} / {stats['defects_total']} fixed ({stats['defects_static']} static, {stats['defects_motion']} motion)",
        ])
        if stats.get("rounds_total", 0) > 0:
            lines.append(f"- **Refinement Rounds:** {stats['rounds_total']} total ({stats.get('rounds_refined', 0)} refined)")
        lines.append("")

        if model.get("rounds"):
            lines.extend(["## Refinement Rounds", "", "| Round | Wave | Path(s) | Status | Fixed Issues |", "| --- | --- | --- | --- | --- |"])
            path_titles = {p["path_id"]: p["title"] for p in model["paths"]}
            for rnd in model["rounds"]:
                if rnd.get("wave"):
                    wave_cell = f"Wave {rnd['wave']} (`{rnd['commit']}`)" if rnd.get("commit") else f"Wave {rnd['wave']}"
                else:
                    wave_cell = "—"
                p_labels = [
                    f"{escape_markdown_cell(path_titles.get(pid, pid))} (`{escape_markdown_cell(pid)}`)"
                    for pid in (rnd.get("path_ids") or [])
                ]
                fix_cell = f"{rnd['defects_fixed']}/{rnd['defects_total']}" if rnd["defects_total"] > 0 else "Clean pass"
                lines.append(
                    f"| {escape_markdown_cell(rnd['label'])} (`{escape_markdown_cell(rnd['round_id'])}`) "
                    f"| {wave_cell} | {', '.join(p_labels) if p_labels else '—'} "
                    f"| {escape_markdown_cell(rnd['status'])} | {fix_cell} |"
                )
            lines.append("")

        src_md = cls.render_markdown_sections(model)
        if src_md:
            lines.extend([src_md.strip(), ""])

        lines.extend(["## Exploration Path Coverage", "", "| Path | Priority | Status | Fixed Issues | Entrance Overview |", "| --- | --- | --- | --- | --- |"])
        src_ctx = model.get("source_context")
        src_ent_lbl = sanitize_display_label(src_ctx.get("source_label"), "Source") if isinstance(src_ctx, dict) else "Source"
        for path_obj in model["paths"]:
            fixed_cnt = sum(1 for d in path_obj["defects"] if d["status"] == "fixed")
            src_rel = path_obj["source_reference"].get("frame_rel") if isinstance(path_obj.get("source_reference"), dict) else None
            base_rel = path_obj["baseline"].get("frame_rel") if path_obj.get("baseline") else None
            fin_rel = path_obj["final"].get("frame_rel") if path_obj.get("final") else None
            ent_parts = [f"[{escape_markdown_cell(src_ent_lbl)}]({src_rel})"] if src_rel else []
            if path_obj.get("entrance_changed") and base_rel and fin_rel:
                ent_parts.append(f"[Before]({base_rel}) / [After]({fin_rel})")
            elif fin_rel or base_rel:
                ent_parts.append(f"[Scene]({fin_rel or base_rel})")
            lines.append(
                f"| {escape_markdown_cell(path_obj['title'])} (`{escape_markdown_cell(path_obj['path_id'])}`) "
                f"| {escape_markdown_cell(path_obj['priority'])} | {escape_markdown_cell(path_obj['status'])} "
                f"| {fixed_cnt}/{len(path_obj['defects'])} | {' · '.join(ent_parts) if ent_parts else '—'} |"
            )

        lines.extend(["", "## All Fixed & Tracked Issues", ""])
        all_defects = [{**d, "path_title": p["title"]} for p in model["paths"] for d in p["defects"]]
        if not all_defects:
            lines.append("No visual or motion defects were recorded in this session.")
        else:
            for defect in all_defects:
                cat_label = "Motion & Transition" if defect["category"] == "motion" else "Static Layout"
                lines.extend([
                    f"### [{defect['status'].upper()}] {defect['title']} (`{defect['defect_id']}`)", "",
                    f"- **Exploration Path:** {defect['path_title']} (`{defect['path_id']}`)",
                ])
                if defect["scene_screen"]:
                    lines.append(f"- **Scene:** `{defect['scene_screen']}`")
                lines.append(f"- **Category / Severity:** {cat_label} / {defect['severity']}")
                if defect.get("what_changed"):
                    lines.append("- **What Changed:**")
                    lines.extend(f"  - {bullet}" for bullet in defect["what_changed"])
                else:
                    for side_key, label in (("before", "Before"), ("after", "After")):
                        if defect[side_key]["note"]:
                            lines.append(f"- **{label}:** {defect[side_key]['note']}")
                if defect["fix_summary"]:
                    lines.append(f"- **Technical Change:** {defect['fix_summary']}")
                if defect["changed_files"]:
                    lines.append(f"- **Changed Files:** {', '.join(f'`{f}`' for f in defect['changed_files'])}")
                lines.append("")

                if defect["compare_video_rel"]:
                    lines.append(f"- **Side-by-Side Motion Clip:** [compare.mp4]({defect['compare_video_rel']})")
                elif defect["before"]["video_rel"] or defect["after"]["video_rel"]:
                    video_parts = [
                        f"[{label}]({defect[sk]['video_rel']})"
                        for sk, label in (("before", "Before Clip"), ("after", "After Clip")) if defect[sk]["video_rel"]
                    ]
                    lines.append(f"- **Motion Clips:** {' | '.join(video_parts)}")

                if defect["before"]["frame_rel"] or defect["after"]["frame_rel"]:
                    three_way = cls.render_defect_three_way_table(defect, src_ctx["source_label"]) if isinstance(src_ctx, dict) else None
                    if three_way:
                        lines.extend(three_way)
                    else:
                        b_cell = f"![Before]({defect['before']['frame_rel']})" if defect["before"]["frame_rel"] else "_No frame_"
                        a_cell = f"![After]({defect['after']['frame_rel']})" if defect["after"]["frame_rel"] else "_No frame_"
                        lines.extend(["", "| Before | After |", "| --- | --- |", f"| {b_cell} | {a_cell} |"])
                lines.append("")

        return "\n".join(lines).rstrip() + "\n"

    @classmethod
    def render_offline_html(cls, model: dict[str, Any]) -> str:
        """Render 100% offline self-contained interactive HTML comparison report from static templates."""
        if "graph_layout" not in model:
            layout = GraphLayoutEngine.compute_layout(
                list(model.get("screens") or []), list(model.get("paths") or []),
                root_screen=str(model.get("root_screen") or "") or None,
            )
            model = {**model, "graph_layout": layout}
        app_title = sanitize_display_label(model.get("app_name") or "Auto Refine", "Auto Refine")
        payload_json = json.dumps(model, ensure_ascii=False).replace("</", "<\\/")
        return (
            _read_template("report.html")
            .replace("{{TITLE_ESCAPED}}", html.escape(f"{app_title} — Before / After Comparison Report"), 1)
            .replace("/*__REPORT_CSS__*/", _read_template("report.css"), 1)
            .replace("/*__REPORT_JS__*/", _read_template("report.js"), 1)
            .replace("{{PAYLOAD_JSON}}", payload_json, 1)
        )

    @classmethod
    def write_latest_pointer(cls, pointer_path: str, index_html_path: str) -> str:
        """Write a 100% offline relative HTML redirect at `.auto-refine/latest-report.html`."""
        pointer_abs = os.path.abspath(pointer_path)
        os.makedirs(os.path.dirname(pointer_abs), exist_ok=True)
        rel_target = _rel_path(os.path.abspath(index_html_path), os.path.dirname(pointer_abs)) or ""
        escaped = html.escape(rel_target)
        content = (
            '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="UTF-8" />\n'
            f'<meta http-equiv="refresh" content="0; url={escaped}" />\n'
            "<title>Latest Auto-Refine Comparison Report</title>\n</head>\n"
            f'<body>\n<p>Redirecting to <a href="{escaped}">{escaped}</a>...</p>\n'
            f"<script>window.location.replace({json.dumps(rel_target)});</script>\n</body>\n</html>\n"
        )
        atomic_write_text(pointer_abs, content)
        return pointer_abs

    def _package_paths(self, projected: dict[str, Any], target_out_dir: str) -> list[dict[str, Any]]:
        packager = MediaPackager(self.session_dir, self.repo_root, target_out_dir, stitch_videos=self.stitch_videos)
        packaged_paths: list[dict[str, Any]] = []
        for path_obj in projected.get("paths", []):
            pid = str(path_obj["path_id"])
            path_media_dir = os.path.join(target_out_dir, "media", pid)
            base_pkg = packager.package_snapshot(path_obj.get("baseline"), path_media_dir, "baseline")
            fin_pkg = packager.package_snapshot(path_obj.get("final"), path_media_dir, "final")
            pkg_defects = [packager.package_defect(d, pid) for d in path_obj.get("defects", [])]

            base_file = os.path.join(target_out_dir, base_pkg["frame_rel"]) if (base_pkg and base_pkg.get("frame_rel")) else None
            fin_file = os.path.join(target_out_dir, fin_pkg["frame_rel"]) if (fin_pkg and fin_pkg.get("frame_rel")) else None
            entrance_changed = MediaPackager.frames_visually_differ(base_file, fin_file)
            entrance_anns = (
                MediaPackager.detect_diff_annotations(base_file, fin_file)
                if (entrance_changed and base_file and fin_file)
                else []
            )
            packaged_paths.append({
                "path_id": pid, "title": str(path_obj.get("title") or pid), "priority": str(path_obj.get("priority") or "P1"),
                "status": str(path_obj.get("status") or "pending"), "entry_screen": str(path_obj.get("entry_screen") or ""),
                "focus_screen": str(path_obj.get("focus_screen") or ""), "direct_entry": bool(path_obj.get("direct_entry", False)),
                "conditions": dict(path_obj.get("conditions") or {}), "tags": list(path_obj.get("tags") or []),
                "discovery_source": str(path_obj.get("discovery_source") or "accessibility_tree"),
                "steps": list(path_obj.get("steps") or []), "baseline": base_pkg, "final": fin_pkg,
                "entrance_changed": entrance_changed, "entrance_annotations": entrance_anns, "defects": pkg_defects,
            })
        return packaged_paths

    def build(self) -> dict[str, Any]:
        """Build an immutable report generation under `report/generations/<gen_id>/` and atomically publish `report/current.json`."""
        if not os.path.isfile(self.map_path):
            raise FileNotFoundError(f"Missing exploration_map.json: {self.map_path}")

        current_json_path = os.path.join(self.out_dir, "current.json")
        with locked_file(current_json_path):
            raw_map = load_map(self.map_path)
            diag = validate_map(self.map_path)
            if not diag["valid"]:
                raise ValueError("Invalid exploration_map.json (single-root validation failed): " + "; ".join(diag["errors"]))

            projected = GraphLayoutEngine.project_v2_session(self.session_dir, raw_map)
            root_screen = str(projected["root_screen"] or "")

            gen_id = f"gen-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
            gen_rel_dir = f"generations/{gen_id}"
            gen_dir = os.path.join(self.out_dir, "generations", gen_id)
            os.makedirs(os.path.join(gen_dir, "media"), exist_ok=True)

            published_pointer = False
            try:
                packaged_paths = self._package_paths(projected, gen_dir)

                all_defects = [d for p in packaged_paths for d in p["defects"]]
                motion_defects = sum(1 for d in all_defects if d["category"] == "motion")
                source_context = self.package_source_context(
                    session_dir=self.session_dir, raw_map=projected, packaged_paths=packaged_paths,
                    repo_root=self.repo_root, out_dir=gen_dir, include_raw_instructions=self.include_raw_instructions,
                )
                packaged_media_files = sum(len(files) for _, _, files in os.walk(os.path.join(gen_dir, "media")))
                packaged_paths, packaged_rounds, rounds_explicit = self.reconstruct_rounds_and_enrich(
                    self.session_dir, projected, packaged_paths
                )
                display_profile = DisplaySpecResolver.resolve_for_session(self.session_dir, projected, packaged_paths)
                screens = list(projected.get("screens") or [])
                graph_layout = GraphLayoutEngine.compute_layout(screens, packaged_paths, root_screen=root_screen or None)
                if len(graph_layout["nodes"]) != len(screens):
                    raise AssertionError(f"Graph layout node count ({len(graph_layout['nodes'])}) != screens_total ({len(screens)}).")

                published_at = utc_now_iso()
                model: dict[str, Any] = {
                    "session_id": projected.get("session_id") or os.path.basename(self.session_dir),
                    "app_name": sanitize_display_label(projected.get("app_name") or "Application", "Application"),
                    "platform": projected.get("platform") or "", "root_screen": root_screen,
                    "discovery_sources": list(projected.get("discovery_sources") or []), "generated_at": published_at,
                    "device_display": display_profile, "screens": screens, "paths": packaged_paths, "rounds": packaged_rounds,
                    "rounds_explicit": rounds_explicit, "graph_layout": graph_layout,
                    "stats": {
                        "screens_total": len(screens), "paths_total": len(packaged_paths),
                        "paths_passed": sum(1 for p in packaged_paths if p["status"] == "passed"),
                        "defects_total": len(all_defects), "defects_fixed": sum(1 for d in all_defects if d["status"] == "fixed"),
                        "defects_static": len(all_defects) - motion_defects, "defects_motion": motion_defects,
                        "rounds_total": len(packaged_rounds), "rounds_refined": sum(1 for r in packaged_rounds if r.get("refined")),
                        "packaged_media_files": packaged_media_files,
                    },
                }
                if source_context is not None:
                    model["source_context"] = source_context

                index_path = os.path.join(gen_dir, "index.html")
                summary_path = os.path.join(gen_dir, "summary.md")
                manifest_path = os.path.join(gen_dir, "manifest.json")
                media_dir = os.path.join(gen_dir, "media")

                # Phase 1: render all report artifacts in memory before writing into the unpublished generation directory.
                html_output = self.inject_source_html(self.render_offline_html(model), model)
                summary_output = self.render_summary_markdown(model)
                manifest_payload = {
                    "session_id": model["session_id"],
                    "generation_id": gen_id,
                    "report_dir": gen_dir,
                    "index_html": index_path,
                    "summary_md": summary_path,
                    "stats": model["stats"],
                }
                manifest_output = json.dumps(manifest_payload, indent=2) + "\n"

                # Phase 2: write complete immutable generation bundle into private `generations/<gen_id>/`.
                _write_generation_file(index_path, html_output.encode("utf-8"))
                _write_generation_file(summary_path, summary_output.encode("utf-8"))
                _write_generation_file(manifest_path, manifest_output.encode("utf-8"))

                # Phase 3: single atomic JSON pointer commit via `report/current.json` (zero symlinks).
                current_payload = {
                    "schema_version": 1,
                    "session_id": model["session_id"],
                    "generation_id": gen_id,
                    "generation_dir": gen_rel_dir,
                    "index_html": f"{gen_rel_dir}/index.html",
                    "summary_md": f"{gen_rel_dir}/summary.md",
                    "manifest_json": f"{gen_rel_dir}/manifest.json",
                    "media_dir": f"{gen_rel_dir}/media",
                    "stats": model["stats"],
                    "published_at": published_at,
                }
                save_json(current_json_path, current_payload)
                published_pointer = True
            except BaseException:
                if not published_pointer and os.path.exists(gen_dir):
                    shutil.rmtree(gen_dir, ignore_errors=True)
                raise

            # Offline convenience redirect at `report/index.html` and optional `.auto-refine/latest-report.html`.
            self.write_latest_pointer(os.path.join(self.out_dir, "index.html"), index_path)
            write_session_manifest(self.session_dir)

            if self.latest_pointer:
                ptr_target: str | None = self.latest_pointer
            elif os.path.basename(os.path.dirname(self.session_dir)) == "runs":
                ptr_target = os.path.abspath(os.path.join(self.session_dir, "..", "..", "latest-report.html"))
            else:
                ptr_target = None

            resolved_pointer = self.write_latest_pointer(ptr_target, index_path) if ptr_target else None
            return {
                "generation_id": gen_id,
                "generation_dir": gen_dir,
                "current_json": current_json_path,
                "media_dir": media_dir,
                "index_html": index_path,
                "summary_md": summary_path,
                "manifest_json": manifest_path,
                "latest_pointer": resolved_pointer,
                "stats": model["stats"],
            }


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

infer_display_profile_from_dimensions = DisplaySpecResolver.infer_from_dimensions
resolve_session_display_profile = DisplaySpecResolver.resolve_for_session

_resolve_media_path = MediaPackager.resolve_media_path
_copy_image_asset = MediaPackager.copy_image_asset
probe_video_stream = MediaPackager.probe_video_stream
trim_or_transcode_clip = MediaPackager.trim_or_transcode_clip
stitch_side_by_side = MediaPackager.stitch_side_by_side
compute_stitched_video_layout = MediaPackager.compute_stitched_video_layout
safe_video_dimensions = MediaPackager.safe_video_dimensions
frames_visually_differ = MediaPackager.frames_visually_differ
detect_diff_annotations = MediaPackager.detect_diff_annotations

project_v2_session_for_report = GraphLayoutEngine.project_v2_session
tarjan_sccs = GraphLayoutEngine.tarjan_sccs
compute_layered_graph_layout = GraphLayoutEngine.compute_layout

_load_baseline_divergences = ReportBuilder._load_baseline_divergences
reconstruct_session_rounds = ReportBuilder.reconstruct_rounds
package_source_context = ReportBuilder.package_source_context
render_markdown_sections = ReportBuilder.render_markdown_sections
render_defect_three_way_table = ReportBuilder.render_defect_three_way_table
inject_source_html = ReportBuilder.inject_source_html
render_summary_markdown = ReportBuilder.render_summary_markdown
render_offline_html = ReportBuilder.render_offline_html
write_latest_pointer = ReportBuilder.write_latest_pointer


def package_snapshot_media(
    snapshot: dict[str, Any] | None, dst_dir: str, stem: str,
    session_dir: str, repo_root: str, out_dir: str, stitch_videos: bool,
) -> dict[str, Any] | None:
    return MediaPackager(session_dir, repo_root, out_dir, stitch_videos=stitch_videos).package_snapshot(snapshot, dst_dir, stem)


def package_defect_media(
    defect: dict[str, Any], path_id: str, session_dir: str, repo_root: str, out_dir: str, stitch_videos: bool
) -> dict[str, Any]:
    return MediaPackager(session_dir, repo_root, out_dir, stitch_videos=stitch_videos).package_defect(defect, path_id)


def build_report(
    session_dir: str, map_path: str | None = None, out_dir: str | None = None,
    latest_pointer: str | None = None, stitch_videos: bool = True, include_raw_instructions: bool = False,
) -> dict[str, Any]:
    return ReportBuilder(
        session_dir, map_path=map_path, out_dir=out_dir, latest_pointer=latest_pointer,
        stitch_videos=stitch_videos, include_raw_instructions=include_raw_instructions,
    ).build()

# ---------------------------------------------------------------------------
# Per-project HTTP Byte-Range Report Hub
# ---------------------------------------------------------------------------

import datetime as dt
import html
import http.server
import json
import mimetypes
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from contextlib import suppress
from typing import Any

from _autorefine.primitives import assert_within_real_root, save_json, utc_now_iso

DEFAULT_HOST = "0.0.0.0"
PORT_RANGE_START = 41000
PORT_RANGE_SPAN = 8000
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9.+_-]+$")
CHUNK_SIZE = 64 * 1024
_CONN_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError)

EXTRA_MIME_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/x-m4v", ".mov": "video/quicktime", ".webm": "video/webm",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8", ".txt": "text/plain; charset=utf-8",
}
NO_STORE_EXTENSIONS = {".html", ".htm", ".json"}


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _bind_tcp(host: str, port: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return int(sock.getsockname()[1])


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP Range header (`bytes=start-end`). Returns None if invalid."""
    if not range_header or file_size <= 0:
        return None
    header = range_header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_str, end_str = (part.strip() for part in spec.split("-", 1))
    try:
        if start_str == "":
            suffix = int(end_str)
            return (max(0, file_size - suffix), file_size - 1) if suffix > 0 else None
        start = int(start_str)
        end = int(end_str) if end_str != "" else file_size - 1
    except ValueError:
        return None
    return (start, min(end, file_size - 1)) if (0 <= start < file_size and end >= start) else None


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class SessionDiscovery:
    """Discovers session reports under `runs_root`, infers legacy round stats, and renders the Hub UI."""

    def __init__(self, runs_root: str) -> None:
        self.runs_root = os.path.abspath(runs_root)

    @classmethod
    def _infer_legacy_round_stats(
        cls, emap: dict[str, Any], state: dict[str, Any], defects: list[dict[str, Any]]
    ) -> tuple[int, int]:
        round_order: list[str] = []
        round_runs: dict[str, set[str]] = {}
        round_dts: list[tuple[str, dt.datetime]] = []
        refined_ids: set[str] = set()

        for source in (state.get("rounds"), emap.get("rounds")):
            for entry in (source if isinstance(source, list) else ()):
                if not isinstance(entry, dict):
                    continue
                rid = str(entry.get("round_id") or "").strip()
                if not rid:
                    continue
                if rid not in round_order:
                    round_order.append(rid)
                frames = entry.get("audited_frames") if isinstance(entry.get("audited_frames"), list) else []
                round_runs.setdefault(rid, set()).update(_extract_run_tokens(entry.get("run_dir"), *frames))
                rdt = _parse_iso_utc(entry.get("recorded_at"))
                if rdt is not None and not any(existing == rid for existing, _ in round_dts):
                    round_dts.append((rid, rdt))
                if isinstance(entry.get("defect_ids"), list) and entry["defect_ids"]:
                    refined_ids.add(rid)

        round_dts.sort(key=lambda item: item[1])
        unmatched = 0
        for defect in defects:
            drid = str(defect.get("round_id") or "").strip()
            if drid:
                if drid not in round_order:
                    round_order.append(drid)
                refined_ids.add(drid)
                continue

            evidence_fields = [
                (defect.get(sk) or {}).get(f)
                for sk in ("after", "before") if isinstance(defect.get(sk), dict)
                for f in ("frame", "video", "run_dir")
            ]
            ev_toks = set(_extract_run_tokens(*evidence_fields))
            matched = next((rid for rid in round_order if ev_toks & round_runs.get(rid, set())), None)
            if not matched and round_dts:
                ddt = _parse_iso_utc(defect.get("updated_at") or defect.get("created_at"))
                if ddt is not None:
                    tol = dt.timedelta(seconds=15)
                    matched = next((rid for rid, rdt in round_dts if ddt <= rdt + tol), round_dts[-1][0])
            if matched:
                refined_ids.add(matched)
            else:
                unmatched += 1

        total = len(round_order)
        if not total:
            return (0, 0)
        if refined_ids:
            refined = len(refined_ids)
        elif unmatched > 0:
            refined = min(total, unmatched)
        else:
            refined = 0
        return (total, min(total, refined))

    @classmethod
    def _format_run_timestamp(cls, iso_str: str) -> str:
        raw = str(iso_str or "").strip()
        if not raw:
            return "Unknown time"
        match = re.match(
            r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2})?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", raw
        )
        if not match:
            return raw
        tz = match.group(3) or ""
        if tz == "Z":
            tz_suffix = " UTC"
        elif tz:
            tz_suffix = f" {tz}"
        else:
            tz_suffix = ""
        return f"{match.group(1)} {match.group(2)}{tz_suffix}"

    @classmethod
    def _resolve_project_name(cls, abs_root: str) -> str:
        project_name = os.path.basename(os.path.dirname(abs_root))
        if project_name in (".auto-refine", "", "/"):
            return os.path.basename(os.path.dirname(os.path.dirname(abs_root))) or "Auto Refine"
        if os.path.basename(abs_root) != "runs":
            return os.path.basename(abs_root) or project_name
        return project_name

    @classmethod
    def _render_run_row(cls, run: dict[str, Any], *, is_latest: bool, multiple_apps: bool) -> str:
        st = run["stats"]
        pct = round((st["paths_passed"] / st["paths_total"]) * 100) if st["paths_total"] > 0 else 0
        all_done = (
            st["paths_total"] > 0
            and st["paths_passed"] == st["paths_total"]
            and st["defects_fixed"] == st["defects_total"]
        )
        ts_raw = run.get("updated_at") or run.get("created_at") or ""
        ts_fmt = cls._format_run_timestamp(ts_raw)
        if multiple_apps:
            primary_label = run["app_name"]
        elif ts_raw:
            primary_label = ts_fmt
        else:
            primary_label = run["folder_id"]

        r_tot, r_ref = int(st.get("rounds_total") or 0), int(st.get("rounds_refined") or 0)
        if r_tot > 0:
            round_word = "round" if r_tot == 1 else "rounds"
            refined_part = f" &middot; {r_ref} refined" if r_ref > 0 else ""
            rounds_tag = f'<span class="row-tag row-tag-rounds">{r_tot} {round_word}{refined_part}</span>'
        else:
            rounds_tag = ""

        meta_items = [f'<span class="mono">{html.escape(run["folder_id"])}</span>']
        if run.get("platform"):
            meta_items.append(f'<span>{html.escape(run["platform"])}</span>')
        meta_items.extend([
            f'<span>{st["defects_static"]} static, {st["defects_motion"]} motion</span>',
            f'<span>{st["screens_total"]} screens</span>',
        ])
        if multiple_apps and ts_raw:
            meta_items.append(f"<span>{html.escape(ts_fmt)}</span>")

        search_blob = " ".join(
            [run["session_id"], run["folder_id"], run["app_name"], run.get("platform", ""), ts_raw, ts_fmt]
        ).lower()
        latest_tag = '<span class="row-tag">Latest</span>' if is_latest else ""
        meta_html = '<span class="meta-sep">&middot;</span>'.join(meta_items)
        status_cls = "passed" if all_done else "in_progress"
        return (
            f'<a class="run-row" href="{html.escape(run["url_path"])}" '
            f'data-session-id="{html.escape(run["folder_id"])}" data-search="{html.escape(search_blob)}">'
            f'<div class="run-row-top"><div class="run-row-title-group">'
            f'<span class="status-dot {status_cls}" aria-hidden="true"></span>'
            f'<span class="run-row-title">{html.escape(primary_label)}</span>{latest_tag}{rounds_tag}</div>'
            f'<div class="run-row-right"><span class="run-row-metrics">'
            f'{st["paths_passed"]}/{st["paths_total"]} paths &middot; {st["defects_fixed"]}/{st["defects_total"]} fixed</span>'
            f'<span class="run-row-arrow" aria-hidden="true">&rarr;</span></div></div>'
            f'<div class="meta-row run-row-meta">{meta_html}</div>'
            f'<div class="progress-bar"><div class="progress-fill" style="width:{pct}%"></div></div></a>'
        )

    def discover(self) -> list[dict[str, Any]]:
        """Discover all auto-refine runs with reports under `self.runs_root`, newest-first."""
        abs_runs = os.path.realpath(self.runs_root)
        try:
            entries = os.listdir(abs_runs) if os.path.isdir(abs_runs) else []
        except OSError:
            return []

        candidates: list[tuple[str, str, str]] = []
        root_active = resolve_published_report_dir(os.path.join(abs_runs, "report"))
        if os.path.isfile(os.path.join(root_active, "index.html")):
            candidates.append((os.path.basename(abs_runs), abs_runs, root_active))
        for name in entries:
            if not name or name.startswith(".") or not SESSION_ID_RE.match(name):
                continue
            sdir = os.path.join(abs_runs, name)
            if os.path.isdir(sdir):
                active_report_dir = resolve_published_report_dir(os.path.join(sdir, "report"))
                if os.path.isfile(os.path.join(active_report_dir, "index.html")):
                    candidates.append((name, sdir, active_report_dir))

        discovered: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for folder_id, sdir, active_report_dir in candidates:
            if folder_id in seen_ids:
                continue
            seen_ids.add(folder_id)

            manifest = _load_json_safe(os.path.join(active_report_dir, "manifest.json"))
            emap = _load_json_safe(os.path.join(sdir, "exploration_map.json"))
            brief = _load_json_safe(os.path.join(sdir, "brief.json"))
            defects_doc = _load_json_safe(os.path.join(sdir, "defects.json"))
            state = _load_json_safe(os.path.join(sdir, "state.json"))
            try:
                index_mtime = os.path.getmtime(os.path.join(active_report_dir, "index.html"))
            except OSError:
                index_mtime = 0.0

            stats = manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {}
            updated_at = str(
                emap.get("updated_at") or manifest.get("updated_at")
                or emap.get("created_at") or state.get("updated_at") or ""
            )
            created_at = str(emap.get("created_at") or manifest.get("created_at") or state.get("created_at") or updated_at)
            edges = [e for e in (emap.get("edges") or []) if isinstance(e, dict)]
            defects = [d for d in (defects_doc.get("defects") or []) if isinstance(d, dict)]
            screens_len = len({
                str(n.get("screen") or "") for n in (emap.get("nodes") or [])
                if isinstance(n, dict) and n.get("kind") == "state" and n.get("screen")
            })
            if "rounds_total" in stats:
                r_tot, r_ref = int(stats.get("rounds_total") or 0), int(stats.get("rounds_refined") or 0)
            else:
                r_tot, r_ref = self._infer_legacy_round_stats(emap, state, defects)

            dest = brief.get("destination") if isinstance(brief.get("destination"), dict) else {}
            q_folder = urllib.parse.quote(folder_id, safe="+-_.")
            discovered.append({
                "folder_id": folder_id, "session_id": str(manifest.get("session_id") or folder_id),
                "app_name": str(dest.get("name") or dest.get("target") or state.get("app_name") or "Auto Refine"),
                "platform": str(dest.get("platform") or state.get("platform") or ""),
                "created_at": created_at, "updated_at": updated_at,
                "url_path": f"/runs/{q_folder}/", "session_url_path": f"/sessions/{q_folder}/",
                "stats": {
                    "screens_total": int(stats.get("screens_total", screens_len) or 0),
                    "paths_total": int(stats.get("paths_total", len(edges)) or 0),
                    "paths_passed": int(stats.get("paths_passed", sum(1 for e in edges if e.get("status") == "passed")) or 0),
                    "defects_total": int(stats.get("defects_total", len(defects)) or 0),
                    "defects_fixed": int(stats.get("defects_fixed", sum(1 for d in defects if d.get("status") == "fixed")) or 0),
                    "defects_static": int(stats.get("defects_static", sum(1 for d in defects if (d.get("category") or "static") == "static")) or 0),
                    "defects_motion": int(stats.get("defects_motion", sum(1 for d in defects if d.get("category") == "motion")) or 0),
                    "rounds_total": r_tot, "rounds_refined": r_ref,
                    "packaged_media_files": int(stats.get("packaged_media_files", 0) or 0),
                },
                "_sort_key": (updated_at or created_at or "", index_mtime, folder_id),
            })

        discovered.sort(key=lambda item: item["_sort_key"], reverse=True)
        for item in discovered:
            item.pop("_sort_key", None)
        return discovered

    def render_html(self, runs: list[dict[str, Any]] | None = None) -> str:
        """Render Project Sessions Hub page using static `templates/hub.{html,css,js}`."""
        run_list = self.discover() if runs is None else runs
        project_name = self._resolve_project_name(self.runs_root)

        primary_app = next((r["app_name"] for r in run_list if r.get("app_name")), None)
        heading_title = f"{primary_app} Sessions" if (primary_app and primary_app != "Auto Refine") else f"{project_name} Sessions"

        multiple_apps = len({r["app_name"] for r in run_list if r.get("app_name")}) > 1
        platforms = list(dict.fromkeys(str(r.get("platform") or "").strip() for r in run_list if str(r.get("platform") or "").strip()))
        total_rounds = sum(int((r.get("stats") or {}).get("rounds_total") or 0) for r in run_list)

        session_word = "session" if len(run_list) == 1 else "sessions"
        hero_parts = [f"<span>{len(run_list)} {session_word}</span>"]
        if total_rounds > 0:
            round_word = "round" if total_rounds == 1 else "rounds"
            hero_parts.append(f'<span class="meta-sep">&middot;</span><span>{total_rounds} {round_word}</span>')
        if platforms:
            hero_parts.append(f'<span class="meta-sep">&middot;</span><span>{html.escape(", ".join(platforms))}</span>')

        rows_html = [
            self._render_run_row(run, is_latest=(idx == 0), multiple_apps=multiple_apps)
            for idx, run in enumerate(run_list)
        ]
        if rows_html:
            rows_markup = f'<div id="runs-list" class="runs-list" aria-label="Session Catalog List">\n{"".join(rows_html)}\n</div>'
        else:
            rows_markup = (
                '<div class="empty-state"><div class="empty-title">No session reports yet</div>'
                '<p class="empty-sub">Run <code class="mono">autorefine.py report build --session-dir ...</code> or finish an '
                '<code class="mono">/auto-refine</code> session to populate historical sessions here.</p></div>'
            )

        if len(run_list) > 1:
            search_bar = (
                '<div class="filter-bar"><input id="run-filter" class="filter-input" type="search" '
                'placeholder="Filter by session ID, app, or platform..." autocomplete="off" />'
                f'<span id="run-count" class="filter-count">{len(run_list)} sessions</span></div>'
            )
        else:
            search_bar = ""

        replacements = (
            ("/*__HUB_CSS__*/", _read_template("hub.css")),
            ("/*__HUB_JS__*/", _read_template("hub.js")),
            ("{{HERO_META_HTML}}", "".join(hero_parts)),
            ("{{LATEST_CTA}}", '<a class="btn" href="/latest">Latest Session &rarr;</a>' if run_list else ""),
            ("{{SEARCH_BAR_MARKUP}}", search_bar),
            ("{{ROWS_MARKUP}}", rows_markup),
            ("{{RUNS_ROOT_ESCAPED}}", html.escape(self.runs_root)),
        )
        tpl = _read_template("hub.html")
        for token, value in replacements:
            tpl = tpl.replace(token, value, 1)
        return tpl.replace("{{HEADING_TITLE_ESCAPED}}", html.escape(heading_title))


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Multi-threaded HTTP server with address reuse and daemon worker threads."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self, server_address: tuple[str, int], RequestHandlerClass: Any, *, runs_root: str, state_file: str
    ) -> None:
        self.runs_root = os.path.realpath(runs_root)
        self.state_file = os.path.abspath(state_file)
        super().__init__(server_address, RequestHandlerClass)


class RangeHTTPRequestHandler(http.server.BaseHTTPRequestHandler):
    """HTTP/1.1 handler serving the Hub UI, session APIs, and Byte-Range report assets."""

    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def handle(self) -> None:
        try:
            super().handle()
        except _CONN_ERRORS:
            self.close_connection = True

    def _write_head(
        self, status: int, content_type: str, length: int, extra_headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _send_bytes(
        self, status: int, content_type: str, body: bytes,
        *, head_only: bool = False, no_store: bool = True, extra_headers: dict[str, str] | None = None,
    ) -> None:
        headers = dict(extra_headers or {})
        if no_store and "Cache-Control" not in headers:
            headers["Cache-Control"] = "no-store"
        try:
            self._write_head(status, content_type, len(body), headers)
            if not head_only and body:
                self.wfile.write(body)
        except _CONN_ERRORS:
            self.close_connection = True

    def _send_json(self, status: int, payload: Any, *, head_only: bool = False) -> None:
        body = json.dumps(payload, indent=2).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body, head_only=head_only)

    def _serve_file_with_ranges(self, file_path: str, *, head_only: bool = False) -> None:
        try:
            fh = open(file_path, "rb")
        except OSError:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
            return

        with fh:
            try:
                st = os.fstat(fh.fileno())
            except OSError:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
                return

            file_size = st.st_size
            ext = os.path.splitext(file_path)[1].lower()
            content_type = EXTRA_MIME_TYPES.get(ext) or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
            etag, last_modified = f'"{st.st_mtime_ns:x}-{file_size:x}"', self.date_time_string(st.st_mtime)
            headers = {
                "Accept-Ranges": "bytes", "ETag": etag, "Last-Modified": last_modified,
                "Cache-Control": "no-store" if ext in NO_STORE_EXTENSIONS else "public, max-age=60",
            }

            range_header, if_range = self.headers.get("Range"), self.headers.get("If-Range")
            if range_header and if_range and if_range.strip() not in (etag, last_modified):
                range_header = None

            parsed: tuple[int, int] | None = None
            if range_header:
                parsed = parse_byte_range(range_header, file_size)
                if parsed is None:
                    self._send_bytes(
                        416, content_type, b"", head_only=True, no_store=False,
                        extra_headers={**headers, "Content-Range": f"bytes */{file_size}"},
                    )
                    return
                headers["Content-Range"] = f"bytes {parsed[0]}-{parsed[1]}/{file_size}"

            start = parsed[0] if parsed else 0
            length = (parsed[1] - parsed[0] + 1) if parsed else file_size
            try:
                self._write_head(206 if parsed else 200, content_type, length, headers)
                if head_only:
                    return
                if start:
                    fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except _CONN_ERRORS:
                self.close_connection = True

    def _resolve_run_asset(self, session_id: str, rel_subpath: str) -> tuple[int, str | None]:
        if "\x00" in session_id or "\x00" in rel_subpath:
            return (403, None)
        if session_id in (".", "..") or not SESSION_ID_RE.match(session_id):
            return (403, None)

        raw_parts = [part for part in rel_subpath.split("/") if part]
        if any(part in (".", "..") or "\\" in part for part in raw_parts):
            return (403, None)

        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        try:
            report_dir = assert_within_real_root(runs_root, os.path.join(runs_root, session_id, "report"))
        except ValueError:
            return (403, None)

        if not os.path.isdir(report_dir):
            if os.path.basename(runs_root) == session_id and os.path.isdir(os.path.join(runs_root, "report")):
                report_dir = os.path.realpath(os.path.join(runs_root, "report"))
            else:
                return (404, None)

        active_dir = resolve_published_report_dir(report_dir)
        candidate = os.path.join(active_dir, os.path.join(*raw_parts) if raw_parts else "index.html")
        if os.path.isdir(candidate):
            candidate = os.path.join(candidate, "index.html")
        try:
            real_target = assert_within_real_root(active_dir, candidate)
        except ValueError:
            return (403, None)
        return (200, real_target) if os.path.isfile(real_target) else (404, None)

    def _handle_request(self, *, head_only: bool = False) -> None:
        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        discovery = SessionDiscovery(runs_root)
        raw_path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path or "/")

        if raw_path == "/favicon.ico":
            self._send_bytes(204, "text/plain", b"", head_only=True, no_store=False)
            return

        if raw_path == "/__health":
            self._send_json(
                200,
                {
                    "ok": True, "pid": os.getpid(), "port": self.server.server_port,  # type: ignore[attr-defined]
                    "runs_root": runs_root, "run_count": len(discovery.discover()),
                },
                head_only=head_only,
            )
            return

        if raw_path in ("/api/runs", "/api/sessions"):
            runs = discovery.discover()
            self._send_json(
                200,
                {"runs_root": runs_root, "latest_session_id": runs[0]["folder_id"] if runs else None, "runs": runs, "sessions": runs},
                head_only=head_only,
            )
            return

        if raw_path in ("/", "/index.html"):
            self._send_bytes(200, "text/html; charset=utf-8", discovery.render_html().encode("utf-8"), head_only=head_only)
            return

        if raw_path in ("/latest", "/latest/"):
            runs = discovery.discover()
            if not runs:
                self._send_bytes(404, "text/plain; charset=utf-8", b"No auto-refine runs found", head_only=head_only)
                return
            loc = runs[0]["url_path"]
            self._send_bytes(
                302, "text/plain; charset=utf-8", f"Redirecting to {loc}\n".encode("utf-8"),
                head_only=head_only, extra_headers={"Location": loc},
            )
            return

        if raw_path.startswith("/runs/"):
            prefix = "/runs/"
        elif raw_path.startswith("/sessions/"):
            prefix = "/sessions/"
        else:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
            return

        tail = raw_path[len(prefix):]
        if "/" not in tail:
            if not tail or tail in (".", "..") or not SESSION_ID_RE.match(tail):
                self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden", head_only=head_only)
            else:
                loc = f"{prefix}{urllib.parse.quote(tail, safe='+-_.')}/"
                self._send_bytes(
                    301, "text/plain; charset=utf-8", f"Moved to {loc}\n".encode("utf-8"),
                    head_only=head_only, extra_headers={"Location": loc},
                )
            return

        session_id, rel_subpath = tail.split("/", 1)
        status, resolved = self._resolve_run_asset(session_id, rel_subpath)
        if status != 200 or not resolved:
            body = b"Forbidden" if status == 403 else b"Not Found"
            self._send_bytes(status, "text/plain; charset=utf-8", body, head_only=head_only)
            return
        self._serve_file_with_ranges(resolved, head_only=head_only)

    def do_GET(self) -> None:
        self._handle_request(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_request(head_only=True)


class ReportHubServer:
    """Manages port allocation, foreground serving, and background daemon lifecycle for a project's runs root."""

    def __init__(
        self, runs_root: str, *, host: str = DEFAULT_HOST, port: int | None = None, state_file: str | None = None
    ) -> None:
        self.runs_root = os.path.realpath(runs_root)
        self.host = host
        self.port = port
        self.state_file = os.path.abspath(state_file or self.default_state_path(self.runs_root))

    @classmethod
    def default_state_path(cls, runs_root: str) -> str:
        return os.path.abspath(os.path.join(os.path.abspath(runs_root), "..", "server.json"))

    @classmethod
    def default_log_path(cls, state_file: str) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(state_file)), "server.log")

    @classmethod
    def default_port_for(cls, runs_root: str) -> int:
        digest = zlib.crc32(os.path.realpath(runs_root).encode("utf-8")) & 0xFFFFFFFF
        return PORT_RANGE_START + (digest % PORT_RANGE_SPAN)

    @classmethod
    def is_pid_alive(cls, pid: int | None) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    @classmethod
    def _detect_lan_ips(cls) -> list[str]:
        ips: list[str] = []
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, suppress(OSError):
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        with suppress(OSError):
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if ip and not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
        return ips

    @classmethod
    def detect_lan_urls(cls, port: int, subpath: str = "/") -> list[str]:
        norm = "/" + subpath.lstrip("/") if subpath else "/"
        urls = [f"http://{ip}:{port}{norm}" for ip in cls._detect_lan_ips()]
        local_url = f"http://127.0.0.1:{port}{norm}"
        if local_url not in urls:
            urls.append(local_url)
        return urls

    @classmethod
    def _build_urls(cls, port: int, session_id: str | None = None) -> dict[str, Any]:
        lan_ips = cls._detect_lan_ips()
        primary = lan_ips[0] if lan_ips else "127.0.0.1"
        urls: dict[str, Any] = {
            "hub_url": f"http://{primary}:{port}/", "local_hub_url": f"http://127.0.0.1:{port}/",
            "latest_url": f"http://{primary}:{port}/latest", "lan_hub_urls": cls.detect_lan_urls(port, "/"),
        }
        if session_id:
            sp = f"/runs/{urllib.parse.quote(session_id, safe='+-_.')}/"
            urls["session_url"] = f"http://{primary}:{port}{sp}"
            urls["local_session_url"] = f"http://127.0.0.1:{port}{sp}"
            urls["lan_session_urls"] = cls.detect_lan_urls(port, sp)
        return urls

    @classmethod
    def probe_health(cls, host: str, port: int, runs_root: str, timeout: float = 0.6) -> dict[str, Any] | None:
        req = urllib.request.Request(f"http://{host}:{port}/__health", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError):
            return None

        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return None
        if os.path.realpath(str(payload.get("runs_root", ""))) != os.path.realpath(runs_root):
            return None
        return payload

    def _running_payload(
        self, pid: int, port: int, health: dict[str, Any],
        *, session_id: str | None = None, reused: bool | None = None, log_file: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "running": True, "pid": pid, "port": port, "runs_root": self.runs_root,
            "state_file": self.state_file, "run_count": health.get("run_count", 0),
            **self._build_urls(port, session_id=session_id),
        }
        if reused is not None:
            payload["reused"] = reused
        if log_file is not None:
            payload["log_file"] = log_file
        return payload

    def _probe_recorded(
        self, *, session_id: str | None = None, reused: bool | None = None, match_requested_port: bool = True
    ) -> dict[str, Any] | None:
        existing = _load_json_safe(self.state_file)
        if not existing:
            return None
        old_pid, old_port = existing.get("pid"), existing.get("port")
        if not isinstance(old_pid, int) or not isinstance(old_port, int) or not self.is_pid_alive(old_pid):
            return None
        if os.path.realpath(str(existing.get("runs_root") or "")) != self.runs_root:
            return None
        if match_requested_port and self.port is not None and self.port != old_port:
            return None
        health = self.probe_health("127.0.0.1", old_port, self.runs_root)
        if health is None:
            return None
        return self._running_payload(old_pid, old_port, health, session_id=session_id, reused=reused)

    def run_foreground(self) -> int:
        """Run the foreground HTTP server until SIGINT/SIGTERM."""
        os.makedirs(self.runs_root, exist_ok=True)
        bind_port = self.port if self.port is not None else self.default_port_for(self.runs_root)
        httpd = ThreadingHTTPServer(
            (self.host, bind_port), RangeHTTPRequestHandler, runs_root=self.runs_root, state_file=self.state_file
        )
        save_json(self.state_file, {
            "pid": os.getpid(), "host": self.host, "port": int(httpd.server_port),
            "runs_root": self.runs_root, "started_at": utc_now_iso(),
        })

        def _on_signal(_signum: int, _frame: Any) -> None:
            httpd._BaseServer__shutdown_request = True  # type: ignore[attr-defined]

        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
        try:
            httpd.serve_forever(poll_interval=0.25)
        finally:
            httpd.server_close()
            if _load_json_safe(self.state_file).get("pid") == os.getpid():
                with suppress(OSError):
                    os.unlink(self.state_file)
        return 0

    def ensure_running(self, *, session_id: str | None = None, wait_timeout: float = 5.0) -> dict[str, Any]:
        """Ensure a single background streaming server is running for `self.runs_root`."""
        os.makedirs(self.runs_root, exist_ok=True)
        live = self._probe_recorded(session_id=session_id, reused=True, match_requested_port=True)
        if live is not None:
            return live

        probe_port = self.port if self.port is not None else self.default_port_for(self.runs_root)
        health = self.probe_health("127.0.0.1", probe_port, self.runs_root)
        if health is not None and isinstance(health.get("pid"), int):
            live_pid = int(health["pid"])
            save_json(self.state_file, {
                "pid": live_pid, "host": self.host, "port": probe_port,
                "runs_root": self.runs_root, "started_at": utc_now_iso(),
            })
            return self._running_payload(live_pid, probe_port, health, session_id=session_id, reused=True)

        chosen_port = probe_port
        if self.port is None:
            try:
                _bind_tcp(self.host, probe_port)
            except OSError:
                chosen_port = _bind_tcp(self.host, 0)

        with suppress(OSError):
            os.unlink(self.state_file)

        cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "autorefine.py"))
        log_path = self.default_log_path(self.state_file)
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "ab") as log_fh:
            proc = subprocess.Popen(
                [
                    sys.executable, "-B", cli, "report", "serve", "--runs-root", self.runs_root,
                    "--host", self.host, "--port", str(chosen_port), "--state-file", self.state_file,
                ],
                start_new_session=True, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT, close_fds=True,
            )

        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline and proc.poll() is None:
            cur_state = _load_json_safe(self.state_file)
            live_port = int(cur_state["port"]) if isinstance(cur_state.get("port"), int) else chosen_port
            if live_port > 0:
                live_health = self.probe_health("127.0.0.1", live_port, self.runs_root, timeout=0.35)
                if live_health is not None:
                    live_pid = int(live_health.get("pid") or proc.pid)
                    return self._running_payload(
                        live_pid, live_port, live_health, session_id=session_id, reused=False, log_file=log_path
                    )
            time.sleep(0.05)

        raise RuntimeError(
            f"Failed to start autorefine.py report serve on {self.host}:{chosen_port} within {wait_timeout}s; check {log_path}"
        )

    def status(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Return status metadata for the per-project server."""
        live = self._probe_recorded(session_id=session_id, match_requested_port=False)
        if live is not None:
            return live
        return {
            "running": False, "pid": None, "port": None, "runs_root": self.runs_root,
            "state_file": self.state_file, "run_count": len(SessionDiscovery(self.runs_root).discover()),
        }

    def stop(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """Stop the per-project server recorded in `self.state_file`."""
        pid = _load_json_safe(self.state_file).get("pid")
        if not isinstance(pid, int):
            return {"stopped": False, "reason": "not_running", "state_file": self.state_file}
        if not self.is_pid_alive(pid):
            with suppress(OSError):
                os.unlink(self.state_file)
            return {"stopped": False, "reason": "stale_state_removed", "pid": pid, "state_file": self.state_file}

        with suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.is_pid_alive(pid):
            time.sleep(0.05)
        if self.is_pid_alive(pid):
            with suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        with suppress(OSError):
            os.unlink(self.state_file)
        return {"stopped": True, "pid": pid, "state_file": self.state_file}


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

ReusableThreadingHTTPServer = ThreadingHTTPServer
ReportHubHandler = RangeHTTPRequestHandler

default_state_path = ReportHubServer.default_state_path
default_log_path = ReportHubServer.default_log_path
default_port_for = ReportHubServer.default_port_for
is_pid_alive = ReportHubServer.is_pid_alive
detect_lan_urls = ReportHubServer.detect_lan_urls


def discover_runs(runs_root: str) -> list[dict[str, Any]]:
    return SessionDiscovery(runs_root).discover()


def render_hub_html(runs_root: str, runs: list[dict[str, Any]]) -> str:
    return SessionDiscovery(runs_root).render_html(runs)


def run_server(
    runs_root: str, *, host: str = DEFAULT_HOST, port: int | None = None, state_file: str | None = None
) -> int:
    return ReportHubServer(runs_root, host=host, port=port, state_file=state_file).run_foreground()


def ensure_server(
    runs_root: str, *, host: str = DEFAULT_HOST, port: int | None = None,
    state_file: str | None = None, session_id: str | None = None, wait_timeout: float = 5.0,
) -> dict[str, Any]:
    return ReportHubServer(runs_root, host=host, port=port, state_file=state_file).ensure_running(
        session_id=session_id, wait_timeout=wait_timeout
    )


def server_status(runs_root: str, *, state_file: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    return ReportHubServer(runs_root, state_file=state_file).status(session_id=session_id)


def stop_server(runs_root: str, *, state_file: str | None = None, timeout: float = 3.0) -> dict[str, Any]:
    return ReportHubServer(runs_root, state_file=state_file).stop(timeout=timeout)

# ---------------------------------------------------------------------------
# Session Finalization Workflow
# ---------------------------------------------------------------------------

import os
from typing import Any

from _autorefine.primitives import load_json, locked_file, save_json
from _autorefine.ledgers import summarize_behaviors, summarize_defects
from _autorefine.exploration_map import summarize_map, validate_map
from _autorefine.session import bank_baseline, evaluate_state, write_active_session_pointer, write_session_manifest


class InvalidMapError(ValueError):
    """Raised when `exploration_map.json` fails validation, so the session cannot be finalized."""

    def __init__(self, validation: dict[str, Any]) -> None:
        super().__init__("exploration_map.json failed validation")
        self.validation = validation


def finalize_session(state_path: str, *, now: str | None, serve: bool, host: str, port: int) -> dict[str, Any]:
    """Return the finalize summary for the session that owns `state_path`."""
    state = load_json(state_path)
    session_dir = os.path.dirname(os.path.abspath(state_path))
    session_id, runs_root = os.path.basename(session_dir), os.path.dirname(session_dir)
    map_path = os.path.join(session_dir, "exploration_map.json")
    evaluation = evaluate_state(state, now, for_wave=True, session_dir=session_dir)

    report_payload = map_summary = None
    if os.path.isfile(map_path):
        validation = validate_map(map_path)
        if not validation.get("valid"):
            raise InvalidMapError(validation)
        report_payload, map_summary = build_report(session_dir), summarize_map(map_path)

    server_payload = ensure_server(runs_root, host=host, port=port, session_id=session_id) if (serve and report_payload is not None) else None
    behavior_summary = summarize_behaviors(bp) if os.path.isfile(bp := os.path.join(session_dir, "behaviors.json")) else None
    defect_summary = summarize_defects(dp) if os.path.isfile(dp := os.path.join(session_dir, "defects.json")) else None

    completion_status = evaluation.get("completion_status") or ("complete" if evaluation["action"] == "wrap_up" else "in_progress")
    finalized_at = str(evaluation.get("now") or "")
    with locked_file(state_path):
        state = load_json(state_path)
        state["finalized_at"], state["final_completion_status"] = finalized_at, completion_status
        save_json(state_path, state)

    baseline_payload = baseline_ref = None
    if os.path.isfile(brief_path := os.path.join(session_dir, "brief.json")):
        brief = load_json(brief_path)
        dest = brief.get("destination") or {}
        if dest.get("project_path") and (dest.get("target") or dest.get("name")) and dest.get("platform"):
            baseline_payload = bank_baseline(session_dir, brief, completed=(completion_status == "complete"))
            proj, b_path = str(dest["project_path"]), baseline_payload["baseline_path"]
            baseline_ref = os.path.relpath(b_path, proj).replace(os.sep, "/") if os.path.isdir(proj) else b_path
    write_session_manifest(session_dir, baseline_ref=baseline_ref)

    auto_refine_dir = os.path.dirname(runs_root)
    if os.path.isfile(ptr_path := os.path.join(auto_refine_dir, "active_session.json")):
        try:
            ptr_data = load_json(ptr_path)
            raw_sp = ptr_data.get("state_path") if isinstance(ptr_data, dict) else None
            if isinstance(raw_sp, str) and raw_sp.strip():
                resolved_ptr = os.path.abspath(raw_sp if os.path.isabs(raw_sp) else os.path.join(auto_refine_dir, raw_sp))
                if resolved_ptr == os.path.abspath(state_path):
                    write_active_session_pointer(state_path, finalized_at, finalized=True)
        except (OSError, ValueError):
            pass

    return {
        "session_id": session_id, "session_dir": session_dir, "finalized_at": finalized_at,
        "completion_status": completion_status, "evaluation": evaluation,
        "waves": state.get("waves", []), "rounds": state.get("rounds", []),
        "exploration_summary": map_summary, "report": report_payload, "server": server_payload,
        **({"behavior_summary": behavior_summary} if behavior_summary is not None else {}),
        **({"defect_summary": defect_summary} if defect_summary is not None else {}),
        **({"baseline": {"baseline_path": baseline_payload["baseline_path"], "completed": baseline_payload["completed"]}} if baseline_payload is not None else {}),
    }

# ---------------------------------------------------------------------------
# CLI subcommand handlers (`autorefine.py report ...`)
# ---------------------------------------------------------------------------

import argparse
import json



def build_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autorefine.py report build",
        description="Build 100% offline Before/After comparison HTML and Markdown report."
    )
    parser.add_argument("--session-dir", required=True, help="Session directory containing exploration_map.json.")
    parser.add_argument("--map", default=None, help="Optional override path to exploration_map.json.")
    parser.add_argument("--out-dir", default=None, help="Output report directory (default: <session_dir>/report).")
    parser.add_argument(
        "--latest-pointer",
        default=None,
        help="Optional HTML redirect path (e.g. .auto-refine/latest-report.html).",
    )
    parser.add_argument(
        "--no-video-stitch",
        action="store_true",
        help="Copy videos as-is without ffmpeg trimming or side-by-side stitching.",
    )
    parser.add_argument(
        "--include-raw-instructions",
        action="store_true",
        help="Opt in to rendering verbatim user conversation quotes inside report HTML/Markdown.",
    )
    args = parser.parse_args(argv)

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

import argparse
import json



def _build_serve_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autorefine.py report", description="Auto-refine per-project streaming report server")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("ensure", "serve", "status", "stop"):
        p = sub.add_parser(name)
        p.add_argument("--runs-root", required=True, help="Directory containing <session_id>/report/ bundles")
        p.add_argument("--state-file", default=None, help="Override path to server.json")
        if name in ("ensure", "serve"):
            p.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 0.0.0.0)")
            p.add_argument("--port", type=int, default=None, help="Bind port (default: deterministic per project)")
        if name in ("ensure", "status"):
            p.add_argument("--session", default=None, help="Highlight direct URL for this session ID")
        if name in ("ensure", "status", "stop"):
            p.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def serve_cli_main(argv: list[str] | None = None) -> int:
    args = _build_serve_parser().parse_args(argv)

    if args.command == "serve":
        return run_server(args.runs_root, host=args.host, port=args.port, state_file=args.state_file)

    if args.command == "ensure":
        info = ensure_server(
            args.runs_root,
            host=args.host,
            port=args.port,
            state_file=args.state_file,
            session_id=args.session,
        )
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            verb = "Reused" if info.get("reused") else "Started"
            print(f"{verb} auto-refine report server (pid={info['pid']}, port={info['port']})")
            if info.get("session_url"):
                print(f"Latest Session: {info['session_url']}")
            print(f"Runs Hub:       {info['hub_url']}")
            print(f"Latest Redirect:{info['latest_url']}")
        return 0

    if args.command == "status":
        info = server_status(args.runs_root, state_file=args.state_file, session_id=args.session)
        if args.json:
            print(json.dumps(info, indent=2))
        elif info["running"]:
            print(f"Running (pid={info['pid']}, port={info['port']}, runs={info['run_count']})")
            print(f"Runs Hub: {info['hub_url']}")
        else:
            print(f"Stopped (runs={info['run_count']})")
        return 0

    if args.command == "stop":
        info = stop_server(args.runs_root, state_file=args.state_file)
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            print("Stopped" if info.get("stopped") else f"Not stopped ({info.get('reason')})")
        return 0

    return 1

def cli_main(argv: list[str] | None = None) -> int:
    """Entrypoint for `autorefine.py report ...`."""
    raw = list(sys.argv[1:] if argv is None else argv)
    help_text = (
        "usage: autorefine.py report <build|ensure|serve|status|stop> [options]\n\n"
        "Build versioned offline comparison reports and manage the HTTP Byte-Range streaming hub:\n"
        "  build   Build an immutable report generation under <session_dir>/report/generations/\n"
        "  ensure  Start or reuse the background HTTP Range report hub\n"
        "  serve   Run the foreground HTTP Range report hub\n"
        "  status  Show report hub status\n"
        "  stop    Stop the running report hub\n"
    )
    if not raw or raw[0] in ("-h", "--help"):
        print(help_text)
        return 0
    subcmd, rest = raw[0], raw[1:]
    if subcmd == "build":
        return build_cli_main(rest)
    if subcmd in ("ensure", "serve", "status", "stop"):
        return serve_cli_main([subcmd, *rest])
    print(f"Error: unknown report subcommand '{subcmd}'.\n\n{help_text}", file=sys.stderr)
    return 2
