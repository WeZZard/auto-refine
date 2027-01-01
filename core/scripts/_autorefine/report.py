"""Offline Before/After comparison report builder, v2 projection, graph layout, and media packaging (Layer 4)."""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import html
import http.server
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from _autorefine.primitives import (
    add_command,
    assert_within_real_root,
    atomic_write_bytes,
    atomic_write_text,
    is_real_image_file,
    load_json,
    locked_file,
    probe_image_dimensions,
    save_json,
    start_background_process,
    utc_now_iso,
)
from _autorefine.ledgers import (
    load_defects,
    normalize_annotations,
    summarize_defects,
)
from _autorefine.exploration_map import (
    ENTRY_NODE_ID,
    ExplorationMap,
    extract_capture_frames,
    extract_capture_settled_frame,
    load_map,
    summarize_behaviors_data,
    summarize_map,
    validate_map,
)
from _autorefine.task_registry import JourneyHistory, counts
from _autorefine.session import (
    BaselineStore,
    SessionController,
    SessionPacer,
    evaluate_session_completion,
    evaluate_state,
    resolve_baseline_path,
    write_active_session_pointer,
    write_session_manifest,
)

TEMPLATES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "templates"))
_INTERNAL_SOURCE_RE = re.compile(r"\bsource[\s_-]*(?:artifact|entry)\b|^source$", re.IGNORECASE)
_INTERNAL_DEST_RE = re.compile(r"\bdestination[\s_-]*(?:app|project)\b|^destination$", re.IGNORECASE)
_ROUND_STATUS_MAP = {
    "pass": "passed", "passed": "passed", "fail": "failed", "failed": "failed",
    "in_progress": "in_progress", "deferred": "deferred",
}


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def resolve_published_generation(report_dir: str) -> tuple[str | None, str]:
    """Resolve `(generation_id, resolved_dir)` via `report/current.json`, falling back to `(None, report_dir)`."""
    real_report = os.path.realpath(report_dir)
    current_path = os.path.join(real_report, "current.json")
    if os.path.isfile(current_path):
        try:
            current = load_json(current_path)
        except (OSError, ValueError):
            return (None, real_report)
        gen_rel = str(current.get("generation_dir") or "").strip()
        gen_id = str(current.get("generation_id") or "").strip() or None
        if gen_rel:
            try:
                resolved = assert_within_real_root(real_report, os.path.join(real_report, gen_rel))
                if os.path.isdir(resolved):
                    return (gen_id, resolved)
            except ValueError:
                pass
    return (None, real_report)


def resolve_published_report_dir(report_dir: str) -> str:
    """Resolve active immutable generation directory via `report/current.json`, falling back to legacy `report/`."""
    return resolve_published_generation(report_dir)[1]


def _write_generation_file(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def _single_pass_replace(template: str, replacements: dict[str, str]) -> str:
    if not replacements:
        return template
    pattern = re.compile("|".join(re.escape(token) for token in replacements))
    return pattern.sub(lambda match: replacements[match.group(0)], template)


def _is_generation_safe_to_remove(current_json_path: str, gen_id: str) -> bool:
    """Return True only when `current.json` definitely does not point at `gen_id`."""
    if not os.path.lexists(current_json_path):
        return True
    try:
        current = load_json(current_json_path)
    except (OSError, ValueError):
        return False
    if not isinstance(current, dict):
        return False
    return str(current.get("generation_id") or "") != gen_id


def _read_template(name: str) -> str:
    with open(os.path.join(TEMPLATES_DIR, name), "r", encoding="utf-8") as fh:
        return fh.read()


def _page_style(name: str) -> str:
    return _read_template("theme.css") + "\n" + _read_template(name)


def _page_script(name: str) -> str:
    """Bind shared theme controls after the page has created its buttons."""
    return _read_template(name) + "\n" + _read_template("theme.js")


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
    replaced = _INTERNAL_DEST_RE.sub("Destination", _INTERNAL_SOURCE_RE.sub("Source", text))
    cleaned = re.sub(r"\s+", " ", replaced).strip()
    if not cleaned:
        return fallback
    return cleaned[0].upper() + cleaned[1:]


def escape_markdown_cell(raw: Any) -> str:
    """Escape pipes and collapse newlines so multi-line text stays on a single Markdown table row."""
    text = str(raw if raw is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    return "<br>".join(part.strip() for part in text.split("\n")).replace("|", "\\|")


@contextmanager
def _atomic_media_file(dst_path: str, suffix: str) -> Iterator[str]:
    """Publish a completed copy or encode with a single rename in the destination directory."""
    dst_abs = os.path.abspath(dst_path)
    dst_dir = os.path.dirname(dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dst_dir, prefix=f".{os.path.basename(dst_abs)}.", suffix=suffix)
    os.close(fd)
    try:
        yield tmp_path
        os.replace(tmp_path, dst_abs)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


def _atomic_copy_file(src_path: str, dst_path: str) -> None:
    with _atomic_media_file(dst_path, ".tmp") as tmp_path:
        shutil.copy2(src_path, tmp_path)


def _atomic_ffmpeg_write(dst_video: str, cmd: list[str]) -> str:
    with _atomic_media_file(dst_video, ".mp4") as tmp_path:
        subprocess.check_call([*cmd, tmp_path])
    return dst_video


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Clip:
    """Reuse a successful probe only for this packaged file in the current build."""

    path: str

    @cached_property
    def stream(self) -> dict[str, Any]:
        return MediaPackager.probe_video_stream(self.path)

    def dimensions(self) -> list[int] | None:
        if not os.path.isfile(self.path) or not shutil.which("ffprobe"):
            return None
        try:
            info = self.stream
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        width, height = int(info.get("width") or 0), int(info.get("height") or 0)
        return [width, height] if width > 0 and height > 0 else None


class MediaPackager:
    """Resolves, atomically copies, transcodes, stitches, and diffs report media assets."""

    def __init__(self, session_dir: str, repo_root: str, out_dir: str, *, stitch_videos: bool = True) -> None:
        self.session_dir = session_dir
        self.repo_root = repo_root
        self.out_dir = out_dir
        self.stitch_videos = stitch_videos

    def _resolve_pinned(self, raw_path: str | None) -> str | None:
        return self.resolve_media_path(raw_path, self.session_dir, self.repo_root)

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
        return _Clip(video_path).dimensions() if video_path else None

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
        return _atomic_ffmpeg_write(dst_video, cmd_prefix)

    @classmethod
    def stitch_side_by_side(cls, before_mp4: str, after_mp4: str, compare_mp4: str, gap_px: int = 8) -> str:
        """Create a synchronized side-by-side comparison MP4 using scale + pad + hstack."""
        return cls._stitch_clips(_Clip(before_mp4), _Clip(after_mp4), compare_mp4, gap_px)

    @staticmethod
    def _target_height(before_height: int, after_height: int) -> int:
        """Keep both the encoder and annotation layout on the same even pixel height."""
        return max(2, min(720, max(before_height, after_height))) & ~1

    @classmethod
    def _stitch_clips(cls, before: _Clip, after: _Clip, compare_mp4: str, gap_px: int = 8) -> str:
        info_b, info_a = before.stream, after.stream
        target_h = cls._target_height(info_b["height"], info_a["height"])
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
            [
                "ffmpeg", "-y", "-v", "error", "-i", before.path, "-i", after.path,
                "-filter_complex", filter_complex, "-map", "[outv]", "-an", "-r", "30",
                "-video_track_timescale", "30000", "-c:v", "libx264", "-profile:v", "high",
                "-level:v", "4.2", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            ],
        )

    @classmethod
    def compute_stitched_video_layout(
        cls, before_mp4: str, after_mp4: str, gap_px: int = 8
    ) -> dict[str, float] | None:
        """Compute exact normalized [0..1] Before/After pane offsets and widths for `compare.mp4`."""
        return cls._layout_for_clips(_Clip(before_mp4), _Clip(after_mp4), gap_px)

    @classmethod
    def _layout_for_clips(cls, before: _Clip, after: _Clip, gap_px: int = 8) -> dict[str, float] | None:
        try:
            info_b, info_a = before.stream, after.stream
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

        bw, bh = int(info_b.get("width") or 0), int(info_b.get("height") or 0)
        aw, ah = int(info_a.get("width") or 0), int(info_a.get("height") or 0)
        if min(bw, bh, aw, ah) <= 0:
            return None

        target_h = cls._target_height(bh, ah)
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
    def frames_visually_differ(cls, before_path: str | None, after_path: str | None) -> bool:
        """Return True when baseline and final entrance images differ on disk."""
        if not before_path or not after_path:
            return False
        if not (os.path.isfile(before_path) and os.path.isfile(after_path)):
            return False
        try:
            if os.path.getsize(before_path) != os.path.getsize(after_path):
                return True
            with open(before_path, "rb") as fb, open(after_path, "rb") as fa:
                return fb.read() != fa.read()
        except OSError:
            return False

    def _package_media_side(
        self, meta_obj: dict[str, Any], dst_dir: str, stem: str,
        *, frame_key: str, transcode: bool, include_case_id: bool = False,
    ) -> tuple[dict[str, Any], _Clip | None]:
        src_frame = self._resolve_pinned(meta_obj.get(frame_key))
        frame_dst = self.copy_image_asset(src_frame, dst_dir, stem)

        vid_src = self._resolve_pinned(meta_obj.get("video"))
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
        clip = _Clip(vid_dst) if vid_dst else None
        side: dict[str, Any] = {
            "frame_rel": _rel_path(frame_dst, self.out_dir),
            "frame_size": [frame_dim[0], frame_dim[1]] if frame_dim else None,
            "video_rel": _rel_path(vid_dst, self.out_dir),
            "video_size": clip.dimensions() if clip else None,
            "note": str(meta_obj.get("note") or ""),
            "run_dir": str(meta_obj.get("run_dir") or ""),
        }
        if include_case_id:
            side["case_id"] = str(meta_obj.get("case_id") or "")
            side["recorded_at"] = str(meta_obj.get("recorded_at") or "")
        return side, clip

    def package_source_reference(self, frame: str, note: Any, dst_dir: str) -> dict[str, str] | None:
        if not frame:
            return None
        src = self._resolve_pinned(frame)
        copied = self.copy_image_asset(src, dst_dir, "source_reference", require_real=True)
        rel = _rel_path(copied, self.out_dir)
        return {"frame_rel": rel, "note": str(note or "")} if rel else None

    def package_snapshot(self, snapshot: dict[str, Any] | None, dst_dir: str, stem: str) -> dict[str, Any] | None:
        if not snapshot:
            return None
        side, _ = self._package_media_side(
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
        before_side, before_clip = self._package_media_side(
            defect.get("before") or {}, dst_dir, "before", frame_key="frame", transcode=transcode_motion
        )
        after_side, after_clip = self._package_media_side(
            defect.get("after") or {}, dst_dir, "after", frame_key="frame", transcode=transcode_motion
        )

        cmp_vid_dst: str | None = None
        cmp_vid_layout: dict[str, float] | None = None
        if transcode_motion and before_clip and after_clip:
            cmp_vid_dst = self._stitch_clips(before_clip, after_clip, os.path.join(dst_dir, "compare.mp4"))
            cmp_vid_layout = self._layout_for_clips(before_clip, after_clip)

        raw_anns = defect.get("annotations")
        audit_anns = (
            [{**ann, "source": "audit", "auto_detected": False} for ann in normalize_annotations(raw_anns)]
            if isinstance(raw_anns, list) and raw_anns
            else []
        )

        src_ref_pkg = self.package_source_reference(
            str(defect.get("source_frame") or "").strip(), defect.get("source_note"), dst_dir
        )

        out: dict[str, Any] = {
            "defect_id": defect_id, "path_id": path_id, "scene_screen": str(defect.get("scene_screen") or ""),
            "step_index": defect.get("step_index"), "title": str(defect.get("title") or defect_id),
            "category": str(defect.get("category") or "static"), "severity": str(defect.get("severity") or "medium"),
            "status": str(defect.get("status") or "open"), "what_changed": list(defect.get("what_changed") or []),
            "fix_summary": str(defect.get("fix_summary") or ""), "changed_files": list(defect.get("changed_files") or []),
            "annotations": audit_anns, "before": before_side, "after": after_side,
            "compare_video_rel": _rel_path(cmp_vid_dst, self.out_dir),
            "compare_video_size": self.safe_video_dimensions(cmp_vid_dst), "compare_video_layout": cmp_vid_layout,
            "round_id": str(defect.get("round_id") or "").strip() or None,
            "wave": defect.get("wave") if isinstance(defect.get("wave"), int) else None,
        }
        if src_ref_pkg is not None:
            out["source_reference"] = src_ref_pkg
        return out


class GraphTopologyBuilder:
    """Builds single-root screen-level graph topology for client-side Dagre layout."""

    NODE_W = 196
    NODE_H = 58
    VIRTUAL_ROOT_SCREEN_ID = "__ar_virtual_entry__"

    @classmethod
    def build_topology(
        cls, screens: list[dict[str, Any]], paths: list[dict[str, Any]], root_screen: str | None = None
    ) -> dict[str, Any]:
        """Index each path against its screens, preserving first appearance and stable navigation priority."""
        titles: dict[str, str] = {}
        defect_counts: dict[str, int] = {}
        fixed_counts: dict[str, int] = {}
        candidates: dict[str, list[tuple[tuple[bool, bool, bool, bool, int], str]]] = {}
        transitions: dict[tuple[str, str], dict[str, Any]] = {}
        loops: dict[str, dict[str, Any]] = {}

        def ensure_screen(sid: str, title: str = "") -> None:
            if sid and titles.get(sid, sid) == sid:
                titles[sid] = title or sid

        for item in screens:
            ensure_screen(str(item.get("screen_id") or ""), str(item.get("title") or ""))

        for index, path in enumerate(paths):
            pid = str(path.get("path_id") or "")
            entry = str(path.get("entry_screen") or "")
            focus = str(path.get("focus_screen") or "")
            ensure_screen(entry)
            ensure_screen(focus)
            touched = {entry, focus}
            steps = path.get("steps") or []
            last_to = str(steps[-1].get("to_screen") or "") if steps else ""
            for step in steps or [{"from_screen": entry, "to_screen": focus, "action": path.get("title")}]:
                u, v = str(step.get("from_screen") or ""), str(step.get("to_screen") or "")
                ensure_screen(u)
                ensure_screen(v)
                touched.update((u, v))
                if not u or not v:
                    continue
                edge = {
                    "from": u, "to": v, "edge_kind": "self_loop" if u == v else "transition",
                    "path_ids": {}, "action": str(step.get("action") or step.get("accessibility_target") or "navigate"),
                }
                bucket = loops.setdefault(u, edge) if u == v else transitions.setdefault((u, v), edge)
                if pid:
                    bucket["path_ids"][pid] = None

            affected: set[str] = set()
            for defect in path.get("defects") or []:
                scene = str(defect.get("scene_screen") or "").strip()
                affected.add(scene or focus or entry)
                target = scene if scene in titles else (focus if focus in titles else entry)
                if target in titles:
                    defect_counts[target] = defect_counts.get(target, 0) + 1
                    if defect.get("status") == "fixed":
                        fixed_counts[target] = fixed_counts.get(target, 0) + 1

            if pid:
                for sid in touched | affected:
                    rank = (sid not in affected, sid != focus, sid != last_to, sid != entry, index)
                    candidates.setdefault(sid, []).append((rank, pid))

        root = str(root_screen or "").strip()
        if root not in titles:
            first_entry = str(paths[0].get("entry_screen") or "") if paths else ""
            root = first_entry if first_entry in titles else next(iter(titles), "")
        nodes = [
            {
                "screen_id": sid, "title": title, "w": cls.NODE_W, "h": cls.NODE_H,
                "is_root": sid == root, "defect_count": defect_counts.get(sid, 0),
                "fixed_count": fixed_counts.get(sid, 0),
                "path_ids": [pid for _, pid in sorted(candidates.get(sid, []))],
            }
            for sid, title in titles.items()
        ]
        # Normal transitions follow path order, then self-loops follow screen order.
        edges = list(transitions.values()) + [loops[sid] for sid in titles if sid in loops]
        for edge in edges:
            edge["path_ids"] = list(edge["path_ids"])
        return {"root_screen": root, "node_w": cls.NODE_W, "node_h": cls.NODE_H, "nodes": nodes, "edges": edges}


class ReportBuilder:
    """Aggregates session artifacts, media, rounds, and divergences into offline HTML/Markdown reports."""

    def __init__(
        self, session_dir: str, *, map_path: str | None = None, out_dir: str | None = None,
        latest_pointer: str | None = None, stitch_videos: bool = True, include_raw_instructions: bool = False,
        now_override: str | None = None,
    ) -> None:
        self.session_dir = os.path.abspath(session_dir)
        self.map_path = os.path.abspath(map_path) if map_path else os.path.join(self.session_dir, "exploration_map.json")
        self.out_dir = os.path.abspath(out_dir) if out_dir else os.path.join(self.session_dir, "report")
        self.latest_pointer = latest_pointer
        self.stitch_videos = stitch_videos
        self.include_raw_instructions = include_raw_instructions
        self.now_override = now_override
        self.repo_root = find_repo_root(self.session_dir)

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

        return {
            "defect_id": str(defect.get("defect_id") or ""),
            "title": str(defect.get("title") or defect.get("defect_id") or ""),
            "category": str(defect.get("category") or "static"), "severity": str(defect.get("severity") or "medium"),
            "status": str(defect.get("status") or "open"), "scene_screen": primary_screen, "step_index": 1,
            "before": before_obj, "after": after_obj, "annotations": merged_anns,
            "source_frame": defect.get("source_frame"), "source_note": defect.get("source_note"),
            "what_changed": list(defect.get("what_changed") or []),
            "fix_summary": str(defect.get("fix_summary") or ""), "changed_files": list(defect.get("changed_files") or []),
            "round_id": defect.get("round_id"), "wave": defect.get("wave"),
        }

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
    def _build_synthetic_rounds_from_paths(
        cls, enriched_paths: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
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
        return (enriched_paths, out_rounds)

    @classmethod
    def build_rounds_and_enrich(
        cls, packaged_paths: list[dict[str, Any]], *, state_data: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Build per-round summaries from `state.json` and defect metadata without mutating `packaged_paths`."""
        enriched_paths = copy.deepcopy(packaged_paths)
        state = state_data or {}
        wave_commits: dict[int, str] = {}
        round_to_wave: dict[str, int] = {}
        for w_entry in state.get("waves") or []:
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
        pkg_path_by_id = {p["path_id"]: p for p in enriched_paths}
        round_map: dict[str, dict[str, Any]] = {}

        def _ensure(rid: str) -> dict[str, Any]:
            return round_map.setdefault(rid, {
                "round_id": rid, "round_index": None, "wave": round_to_wave.get(rid), "status": "passed",
                "duration_sec": None, "recorded_at": "", "notes": "", "path_ids": [], "defect_ids": [], "run_dirs": [],
            })

        entries = list(state.get("rounds") or [])
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            rid = str(entry.get("round_id") or "").strip()
            if not rid:
                continue
            rec = _ensure(rid)
            if isinstance(entry.get("wave"), int) and entry["wave"] > 0:
                rec["wave"] = entry["wave"]
            rec["status"] = _ROUND_STATUS_MAP.get(str(entry.get("status") or "").strip().lower(), "passed")

            dur = entry.get("total_duration_sec") if entry.get("total_duration_sec") is not None else entry.get("duration_sec")
            if dur is not None:
                with suppress(TypeError, ValueError):
                    rec["duration_sec"] = round(float(dur), 2)

            for field in ("recorded_at", "notes"):
                if entry.get(field):
                    rec[field] = str(entry[field]).strip()

            seen_paths = set(rec["path_ids"])
            for raw_pid in (entry.get("edge_id"), entry.get("path_id"), *(entry.get("path_ids") or [])):
                pid = str(raw_pid or "").strip()
                if pid and pid in known_pids and pid not in seen_paths:
                    rec["path_ids"].append(pid)
                    seen_paths.add(pid)

            if "step_results" in entry:
                for key in ("step_results", "journeys", "builds", "step_count"):
                    rec[key] = entry[key]

            for raw_did in entry.get("defect_ids") or []:
                did = str(raw_did or "").strip()
                if did and did not in rec["defect_ids"]:
                    rec["defect_ids"].append(did)

            run_dir_val = str(entry.get("run_dir") or "").strip()
            if run_dir_val and run_dir_val not in rec["run_dirs"]:
                rec["run_dirs"].append(run_dir_val)

        for pkg_p in enriched_paths:
            pid = pkg_p["path_id"]
            for pkg_d in pkg_p.get("defects") or []:
                rid = str(pkg_d.get("round_id") or "").strip()
                if not rid:
                    continue
                rec = _ensure(rid)
                if isinstance(pkg_d.get("wave"), int) and pkg_d["wave"] > 0 and not rec["wave"]:
                    rec["wave"] = pkg_d["wave"]
                if "step_results" not in rec and pid in known_pids and pid not in rec["path_ids"]:
                    rec["path_ids"].append(pid)

        if not round_map:
            if state.get("journey_progress"):
                return enriched_paths, []
            return cls._build_synthetic_rounds_from_paths(enriched_paths)

        round_list = list(round_map.values())
        for pos, rec in enumerate(round_list, start=1):
            if not rec["round_index"]:
                num_match = re.search(r"0*([1-9][0-9]*)$", rec["round_id"])
                rec["round_index"] = int(num_match.group(1)) if num_match else pos
            rec["defect_keys"] = []

        for pkg_p in enriched_paths:
            pid = pkg_p["path_id"]
            for pkg_d in pkg_p.get("defects") or []:
                did = pkg_d["defect_id"]
                erid = str(pkg_d.get("round_id") or "").strip()
                chosen = (
                    round_map[erid]
                    if (erid and erid in round_map)
                    else (
                        next((c for c in round_list if did in c["defect_ids"] and (not c["path_ids"] or pid in c["path_ids"])), None)
                        or next((c for c in round_list if did in c["defect_ids"]), None)
                        or next((c for c in round_list if pid in c["path_ids"]), None)
                        or (round_list[-1] if round_list else None)
                    )
                )
                if chosen is not None:
                    d_key = f"{pid}::{did}"
                    if d_key not in chosen["defect_keys"]:
                        chosen["defect_keys"].append(d_key)
                    if "step_results" not in chosen and pid not in chosen["path_ids"]:
                        chosen["path_ids"].append(pid)
                    pkg_d["round_id"] = chosen["round_id"]

        for rec in round_list:
            if not rec["path_ids"] and len(enriched_paths) == 1:
                rec["path_ids"].append(enriched_paths[0]["path_id"])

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

            primary_pid = rec["path_ids"][0] if rec["path_ids"] else (enriched_paths[0]["path_id"] if enriched_paths else "")
            packaged_rounds.append(
                cls._make_round_entry(
                    rec["round_id"], r_idx, label, wave=w_num,
                    commit=wave_commits.get(w_num, "") if w_num is not None else "",
                    status=rec["status"], duration_sec=rec["duration_sec"], recorded_at=rec["recorded_at"],
                    notes=rec["notes"], path_ids=rec["path_ids"],
                    primary_path_id=primary_pid if primary_pid in pkg_path_by_id else "",
                    defect_keys=rec["defect_keys"], defects_fixed=fixed_cnt, run_dirs=rec["run_dirs"],
                )
            )
            if "step_results" in rec:
                for key in ("step_results", "journeys", "builds", "step_count"):
                    packaged_rounds[-1][key] = rec[key]
        return (enriched_paths, packaged_rounds)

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
        cls, *, session_dir: str, packaged_paths: list[dict[str, Any]],
        repo_root: str, app_name: str = "", include_raw_instructions: bool = False,
        brief: dict[str, Any] | None = None, map_doc: dict[str, Any] | None = None,
        state_doc: dict[str, Any] | None = None, defects_list: list[dict[str, Any]] | None = None,
        divergences: list[dict[str, Any]] | None = None, now_override: str | None = None,
        use_snapshot: bool = False,
    ) -> dict[str, Any] | None:
        """Package observed behaviors, instructions, guidelines, and committed baseline divergences."""
        brief_path = os.path.join(session_dir, "brief.json")
        map_path = os.path.join(session_dir, "exploration_map.json")
        if brief is None and not use_snapshot:
            brief = load_json(brief_path) if os.path.isfile(brief_path) else None
        if map_doc is None and not use_snapshot and os.path.isfile(map_path):
            map_doc = load_map(map_path)
        beh_summary = summarize_behaviors_data(map_doc) if map_doc is not None else None
        beh_items = ExplorationMap.reviewed_behaviors(map_doc) if map_doc is not None else []
        if divergences is None:
            divergences = cls._load_baseline_divergences(session_dir, brief, repo_root)

        any_source_media = any(
            bool(p.get("source_reference")) or any(bool(d.get("source_reference")) for d in (p.get("defects") or []))
            for p in packaged_paths
        )

        source, destination = (brief or {}).get("source") or {}, (brief or {}).get("destination") or {}
        quality = ExplorationMap.summarize_quality(map_doc)
        is_paired_proto = bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype")
        has_behaviors = bool(beh_summary and (beh_summary.get("total") or beh_summary.get("unrecorded_source_edges")))
        if not (quality["total"] or is_paired_proto or has_behaviors or divergences or any_source_media):
            return None

        source_label = {"prototype": "Source (prototype)", "product": "Source (app)"}.get(source.get("kind"), "Source")
        name = sanitize_display_label(destination.get("name") or destination.get("target") or app_name, "Destination")
        app_label = f"Destination ({name})" if name != "Destination" else name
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
        if use_snapshot:
            comp_res = SessionPacer.evaluate_completion(
                session_dir, now_override=now_override, state_doc=state_doc, brief_doc=brief,
                map_doc=map_doc, defects_list=defects_list, use_snapshot=True,
            )
        else:
            comp_res = evaluate_session_completion(session_dir, now_override=now_override)
        return {
            "source_label": source_label, "app_label": app_label, "source_sha256": source.get("sha256"),
            "instruction_count": len(raw_instructions), "instructions": raw_instructions if publish_quotes else [],
            "guidelines": guidelines,
            "completion_status": str(comp_res.get("completion_status") or "in_progress"),
            "behavior_summary": beh_summary if has_behaviors else None, "behaviors": beh_items, "divergences": divergences,
            "quality": {k: v for k, v in quality.items() if k != "pending"} if quality["total"] else None,
        }

    @classmethod
    def render_markdown_sections(cls, model: dict[str, Any]) -> str:
        """Render Markdown summary blocks for source alignment, behaviors, and back-port items."""
        ctx = model.get("source_context")
        if not isinstance(ctx, dict):
            return ""
        src_lbl = sanitize_display_label(ctx.get("source_label"), "Source")
        app_lbl = sanitize_display_label(ctx.get("app_label"), "Destination")
        badge = {"complete": "COMPLETE", "in_progress": "IN PROGRESS"}.get(
            str(ctx.get("completion_status") or "incomplete"), "INCOMPLETE"
        )
        quality = ctx.get("quality")
        title = "Build Quality and Source Fidelity" if quality and ctx.get("behavior_summary") else (
            "Build Quality" if quality else "Source and Destination Behaviors"
        )
        lines = ["", f"## {title}", "", f"- **Session Completion Status:** `{badge}`"]
        if quality:
            lines.append(f"- **Quality checks passed:** {quality['passed']} / {quality['total']}")
            judges = quality["judge_agreement"]
            if judges["judged_with_two_judges"]:
                lines.append(f"- **Quality checks with initial agreement:** {judges['initial_agreements']} / "
                             f"{judges['judged_with_two_judges']}")
            lines.extend(["", "| Interaction | Check | Status | Evidence |", "| --- | --- | --- | --- |"])
            for item in quality["items"]:
                cells = (item["edge_id"], item.get("item_id", item["check_type"]), item["status"], item.get("note", ""))
                lines.append("| " + " | ".join(escape_markdown_cell(value) for value in cells) + " |")
            lines.append("")
        if ctx.get("source_sha256"):
            lines.append(f"- **Locked {src_lbl} SHA-256:** `{ctx['source_sha256'][:16]}…`")

        beh_sum = ctx.get("behavior_summary")
        for edge_id in (beh_sum or {}).get("unrecorded_source_edges", []):
            lines.append(f"- Source behavior evidence is still required for {escape_markdown_cell(edge_id)}.")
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
                f"| Behavior | Given / When | {escape_markdown_cell(src_lbl)} | {escape_markdown_cell(app_lbl)} | Status | Evidence and rationale |",
                "| --- | --- | --- | --- | --- | --- |",
            ])
            for beh in behaviors:
                if not isinstance(beh, dict):
                    continue
                app_obs = ((beh.get("app_observation") or {}).get("then_app")) or "—"
                gw = f"Given {beh.get('given', '')} When {beh.get('when', '')}"
                t_cell = f"{escape_markdown_cell(beh.get('title', beh.get('behavior_id')))} (`{escape_markdown_cell(beh.get('behavior_id'))}`)"
                lines.append(
                    f"| {t_cell} | {escape_markdown_cell(gw)} | {escape_markdown_cell(beh.get('then_source', ''))} "
                    f"| {escape_markdown_cell(app_obs)} | `{escape_markdown_cell(beh.get('status', 'pending'))}` "
                    f"| {escape_markdown_cell(beh.get('verdict_note', ''))} |"
                )

        divergences = ctx.get("divergences") or []
        if divergences:
            lines.extend(["", "### Destination Fixes & Source Back-Port List", ""])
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
        clean_lbl = escape_markdown_cell(sanitize_display_label(source_label, "Source"))
        b_cell = f"![Destination before]({defect['before']['frame_rel']})" if defect["before"]["frame_rel"] else "_No frame_"
        a_cell = f"![Destination after]({defect['after']['frame_rel']})" if defect["after"]["frame_rel"] else "_No frame_"
        return ["", f"| {clean_lbl} | Destination before | Destination after |", "| --- | --- | --- |", f"| ![{clean_lbl}]({src_ref['frame_rel']}) | {b_cell} | {a_cell} |"]

    @classmethod
    def inject_source_html(cls, html_text: str, model: dict[str, Any]) -> str:
        """Inject static `source_alignment.{css,js}` + sanitized `source_context` JSON when present."""
        return cls._add_source_ui(html_text, model.get("source_context"), embedded=False)

    @staticmethod
    def _add_source_ui(html_text: str, ctx: Any, *, embedded: bool) -> str:
        if not isinstance(ctx, dict):
            return html_text
        labels = {
            "source_label": sanitize_display_label(ctx.get("source_label"), "Source"),
            "app_label": sanitize_display_label(ctx.get("app_label"), "Destination"),
        }
        # Generated pages already contain the checklist. Standalone HTML fragments need a full copy.
        if embedded:
            ctx_js = "{...MODEL.source_context, ..." + json.dumps(labels) + "}"
        else:
            ctx_js = json.dumps({**ctx, **labels})
        ctx_js = ctx_js.replace("</", "<\\/")
        css, js = _read_template("source_alignment.css"), _read_template("source_alignment.js")
        snippet = (
            f'\n<style id="ar-source-context-style">\n{css}\n</style>\n'
            f'<script id="ar-source-context-script">\nwindow.__AUTO_REFINE_SOURCE_CTX__ = {ctx_js};\n{js}\n</script>\n'
        )
        return html_text.replace("</body>", snippet + "</body>", 1) if "</body>" in html_text else html_text + snippet

    @classmethod
    def render_summary_markdown(cls, model: dict[str, Any]) -> str:
        stats = model["stats"]
        app_title = sanitize_display_label(model.get("app_name"), "Destination")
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
                if "step_count" in rnd:
                    scope = f"{len(p_labels)} paths · {rnd['step_count']} steps"
                    builds = [f"{b['id']} ({b['passed']}/{b['total']} passed)" for b in rnd["builds"]]
                    p_labels = [scope, *builds]
                fix_cell = f"{rnd['defects_fixed']}/{rnd['defects_total']}" if rnd["defects_total"] > 0 else (
                    "Clean pass" if rnd["status"] == "passed" else "—"
                )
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
        if "graph_topology" not in model:
            topology = GraphTopologyBuilder.build_topology(
                list(model.get("screens") or []), list(model.get("paths") or []),
                root_screen=str(model.get("root_screen") or "") or None,
            )
            model = {**model, "graph_topology": topology}
        app_title = sanitize_display_label(model.get("app_name") or "Auto Refine", "Auto Refine")
        payload_json = json.dumps(model, ensure_ascii=False).replace("</", "<\\/")
        dagre_license = _read_template("dagre.LICENSE").strip().replace("*/", "*\\/")
        dagre_js = f"/*\n{dagre_license}\n*/\n" + _read_template("dagre.min.js").replace("</", "<\\/")
        return _single_pass_replace(
            _read_template("report.html"),
            {
                "{{TITLE_ESCAPED}}": html.escape(f"{app_title} — Before / After Comparison Report"),
                "/*__REPORT_CSS__*/": _page_style("report.css"),
                "/*__DAGRE_JS__*/": dagre_js,
                "/*__REPORT_JS__*/": _page_script("report.js"),
                "{{PAYLOAD_JSON}}": payload_json,
            },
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

    def _package_v2_session(
        self, raw_map: dict[str, Any], defects_list: list[dict[str, Any]], target_out_dir: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Package `exploration_map.json` v2 nodes, edges, captures, and `defects.json` directly into report items."""
        virtual_root = GraphTopologyBuilder.VIRTUAL_ROOT_SCREEN_ID
        nodes_by_id: dict[str, dict[str, Any]] = {}
        screens_by_id: dict[str, dict[str, Any]] = {
            virtual_root: {
                "screen_id": virtual_root, "title": "Entry",
                "description": "Permanent virtual launch entry point.",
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
                    "screen_id": screen, "title": str(node.get("title") or default_title), "description": "",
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
        for defect in defects_list:
            d_edges = [str(eid) for eid in (defect.get("edge_ids") or []) if str(eid) in edge_by_id]
            d_nodes = [str(nid) for nid in (defect.get("node_ids") or []) if str(nid) in nodes_by_id]
            target_eid = (
                d_edges[0]
                if d_edges
                else next((incoming_edge_by_node[n] for n in d_nodes if n in incoming_edge_by_node), fallback_eid)
            )
            if d_nodes:
                screen_nid = d_nodes[0]
            elif target_eid in edge_by_id:
                screen_nid = str(edge_by_id[target_eid].get("to") or "")
            else:
                screen_nid = ""
            primary_screen = str((nodes_by_id.get(screen_nid) or {}).get("screen") or "")
            if target_eid:
                defects_by_edge.setdefault(target_eid, []).append(
                    self._normalize_defect_for_report(defect, primary_screen)
                )

        def _screen_of(nid: str) -> str:
            return virtual_root if nid == ENTRY_NODE_ID else str((nodes_by_id.get(nid) or {}).get("screen") or nid)

        packager = MediaPackager(self.session_dir, self.repo_root, target_out_dir, stitch_videos=self.stitch_videos)
        packaged_paths: list[dict[str, Any]] = []
        for edge in edges:
            eid = str(edge["id"])
            from_screen = _screen_of(str(edge.get("from") or ENTRY_NODE_ID))
            to_screen = _screen_of(str(edge.get("to") or ENTRY_NODE_ID))
            to_node = nodes_by_id.get(str(edge.get("to") or ENTRY_NODE_ID)) or {}
            title = self._edge_display_title(edge, to_screen)
            conditions = dict(to_node.get("environment") or {})
            if to_node.get("dataset_id"):
                conditions["dataset_id"] = to_node["dataset_id"]
            surface = edge.get("surface") if isinstance(edge.get("surface"), dict) else {}

            path_media_dir = os.path.join(target_out_dir, "media", eid)
            base_pkg = packager.package_snapshot(self._capture_to_snapshot(edge.get("initial_capture")), path_media_dir, "baseline")
            fin_pkg = packager.package_snapshot(self._capture_to_snapshot(edge.get("final_capture")), path_media_dir, "final")
            pkg_defects = [packager.package_defect(d, eid) for d in defects_by_edge.get(eid, [])]

            src_snap = self._capture_to_snapshot(edge.get("source_capture")) or {}
            src_ref_pkg = packager.package_source_reference(
                str(src_snap.get("overview_frame") or ""), src_snap.get("note"), path_media_dir
            )

            base_file = os.path.join(target_out_dir, base_pkg["frame_rel"]) if (base_pkg and base_pkg.get("frame_rel")) else None
            fin_file = os.path.join(target_out_dir, fin_pkg["frame_rel"]) if (fin_pkg and fin_pkg.get("frame_rel")) else None
            entrance_changed = MediaPackager.frames_visually_differ(base_file, fin_file)

            path_entry: dict[str, Any] = {
                "path_id": eid, "title": title, "priority": "P0" if edge.get("kind") == "launch" else "P1",
                "status": str(edge.get("status") or "pending"), "entry_screen": from_screen, "focus_screen": to_screen,
                "conditions": conditions, "tags": [str(edge.get("kind") or "ui_action")],
                "discovery_source": str(surface.get("kind") or edge.get("kind") or "accessibility"),
                "steps": [{
                    "step_index": 1, "from_screen": from_screen, "to_screen": to_screen, "action": title,
                    "accessibility_target": str(surface.get("target") or ""), "expected_outcome": "",
                }],
                "baseline": base_pkg, "final": fin_pkg,
                "entrance_changed": entrance_changed, "entrance_annotations": [], "defects": pkg_defects,
            }
            if src_ref_pkg is not None:
                path_entry["source_reference"] = src_ref_pkg
            packaged_paths.append(path_entry)

        # A path can pass through several scenes before settling. Prefer a
        # designated entrance, then the start of an interaction in that state.
        # Only use the end of an incoming transition as a fallback.
        outgoing: dict[str, list[dict[str, Any]]] = {}
        incoming: dict[str, list[dict[str, Any]]] = {}
        for edge, path in zip(edges, packaged_paths, strict=True):
            outgoing.setdefault(edge.get("from", ENTRY_NODE_ID), []).append(edge)
            if path["entry_screen"] != path["focus_screen"]:
                incoming.setdefault(edge.get("to", ENTRY_NODE_ID), []).append(path)

        def entrance_for(node: dict[str, Any]) -> str | None:
            nid = node["id"]
            candidates = [node.get("entrance_frame")]
            for slot in ("final_capture", "initial_capture"):
                for edge in outgoing.get(nid, []):
                    frames = extract_capture_frames(edge.get(slot))
                    if len(frames) > 1:
                        candidates.append(frames[0])
            for frame in candidates:
                if not frame:
                    continue
                asset = packager.copy_image_asset(
                    packager.resolve_media_path(frame, self.session_dir, self.repo_root),
                    os.path.join(target_out_dir, "media", "scenes"), nid, require_real=True,
                )
                if asset:
                    return _rel_path(asset, target_out_dir)
            for side in ("final", "baseline"):
                for path in incoming.get(nid, []):
                    if rel := (path.get(side) or {}).get("frame_rel"):
                        return rel
            return None

        # Variants share one card. A chosen frame on any variant wins.
        by_priority = sorted(nodes_by_id.items(), key=lambda item: not item[1].get("entrance_frame"))
        for nid, node in by_priority:
            screen = screens_by_id[_screen_of(nid)]
            if nid != ENTRY_NODE_ID and not screen.get("entrance_frame_rel"):
                if entrance := entrance_for(node):
                    screen["entrance_frame_rel"] = entrance
                    screen["title"] = node.get("title") or screen["title"]

        return (list(screens_by_id.values()), packaged_paths)

    @staticmethod
    def _journey_rounds(history: JourneyHistory, state: dict[str, Any], paths: list[dict[str, Any]],
                        *, closing: bool) -> list[dict[str, Any]]:
        """Group repairs with the original build and retain the scope as it was integrated."""
        milestones = {r["round_id"]: r for r in state.get("rounds", [])}
        rounds: dict[str, dict[str, Any]] = {}
        for build in history.builds:
            rid = build["round_id"]
            row = rounds.setdefault(rid, {"round_id": rid, "builds": [], "step_results": {}, **milestones.get(rid, {})})
            row["builds"].append({
                "id": build["id"], "status": build["status"], "total": len(build["journeys"]),
                "passed": sum(v == "passed" for v in build["outcomes"].values()),
                "failed": sum(v == "failed" for v in build["outcomes"].values()),
            })
            row["status"] = ("passed" if build["status"] == "passed" else "deferred" if closing else
                             "failed" if build["status"] == "failed" else "in_progress")
            row["path_ids"] = [j["id"] for j in build["journeys"]]
            row["journeys"] = []
            results = {}
            for j in build["journeys"]:
                jid = j["id"]
                row["journeys"].append({"path_id": jid, "title": j["title"], "steps": j["steps"], **counts(j)})
                for step in j["steps"]:
                    key = f"{jid}:{step['step_index']}"
                    case = build["cases"].get(key, {})
                    old = row["step_results"].get(key, {})
                    attempts = old.get("attempts", 0) if old.get("edge_id") == step["edge_id"] else 0
                    results[key] = {"status": case.get("status", "pending"), "edge_id": step["edge_id"],
                                    "attempts": attempts + len(case.get("attempts", []))}
            row.update(step_results=results, step_count=len(results))
        if not history.latest or (history.latest["status"] == "passed" and
                                  (history.data.get("implementation_pending") or any(
                                      history.ready(j) or not history.current(j) for j in history.journeys))):
            rid = f"r{len(rounds) + 1}"
            journeys = [{"path_id": path["path_id"], "title": path["title"], "steps": path["steps"], **counts(path)}
                        for path in paths if "implementation_iterations" in path]
            rounds[rid] = {"round_id": rid, "status": "deferred" if closing else "in_progress",
                           "path_ids": [p["path_id"] for p in journeys], "journeys": journeys, "builds": [],
                           "step_results": {}, "step_count": sum(len(p["steps"]) for p in journeys)}
        return list(rounds.values())

    @staticmethod
    def _group_journeys(
        edge_paths: list[dict[str, Any]], history: JourneyHistory,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Project ordered journeys while counting each issue once."""
        by_id = {p["path_id"]: p for p in edge_paths}
        paths: list[dict[str, Any]] = []
        seen: set[str] = set()
        starts: dict[str, list[str]] = {}
        for path in history.journeys.values():
            pid = path["id"]
            ids = path["edge_ids"]
            steps, defects = [], []
            for i, eid in enumerate(ids, 1):
                if eid not in by_id:
                    raise ValueError(f"Path '{pid}' references missing edge '{eid}'.")
                edge = by_id[eid]
                case = (history.latest or {}).get("cases", {}).get(f"{pid}:{i}", {}) if history.current(pid) else {}
                steps.append({**edge["steps"][0], "step_index": i, "edge_id": eid,
                              "status": case.get("status", "pending")})
                if eid not in seen:
                    defects.extend({**d, "step_index": i, "path_id": pid} for d in edge["defects"])
                    seen.add(eid)
            first, last = by_id[ids[0]], by_id[ids[-1]]
            paths.append({
                **first, "path_id": pid, "title": path["title"], **counts(path),
                "steps": steps, "focus_screen": last["focus_screen"], "defects": defects,
                "status": ("passed" if all(st["status"] == "passed" for st in steps)
                           else "failed" if any(st["status"] == "failed" for st in steps) else "pending"),
            })
            starts.setdefault(first["entry_screen"], []).append(pid)

        # Keep the entry arrows on the map. Inspecting one opens the paths starting there.
        setup = []
        for edge in edge_paths:
            if edge["path_id"] in seen:
                continue
            if "launch" not in edge["tags"] or edge["defects"]:
                paths.append(edge)
            else:
                setup.extend({**edge, "path_id": pid} for pid in starts.get(edge["focus_screen"], [""]))
        return paths, setup

    def stage(self, *, closing: bool = False) -> dict[str, Any]:
        """Build a complete unpublished generation under `report/generations/<gen_id>/`."""
        if not os.path.isfile(self.map_path):
            raise FileNotFoundError(f"Missing exploration_map.json: {self.map_path}")

        raw_map = load_map(self.map_path)
        brief_path = os.path.join(self.session_dir, "brief.json")
        state_path = os.path.join(self.session_dir, "state.json")
        defects_path = os.path.join(self.session_dir, "defects.json")

        brief_doc = load_json(brief_path) if os.path.isfile(brief_path) else None
        state_doc = _load_optional_json(state_path)
        if (state_doc and self.map_path == os.path.join(self.session_dir, "exploration_map.json")
                and (raw_map.get("journeys") or os.path.isfile(os.path.join(self.session_dir, "source", "metadata.json")))):
            state_doc = SessionController(state_path).reconcile_progress(self.now_override)
            raw_map = load_map(self.map_path)
        defects_list = load_defects(defects_path) if os.path.isfile(defects_path) else None
        baseline_divergences = self._load_baseline_divergences(self.session_dir, brief_doc, self.repo_root)

        diag = ExplorationMap.validate_data(raw_map, defects_list=defects_list)
        if not diag["valid"]:
            raise ValueError("Invalid exploration_map.json (single-root validation failed): " + "; ".join(diag["errors"]))

        dest = (brief_doc or {}).get("destination") or {}
        app_name = str(dest.get("name") or dest.get("target") or state_doc.get("app_name") or "Destination")
        platform = str(dest.get("platform") or state_doc.get("platform") or "")
        root_screen = GraphTopologyBuilder.VIRTUAL_ROOT_SCREEN_ID

        gen_id = f"gen-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:8]}"
        gen_rel_dir = f"generations/{gen_id}"
        gen_dir = os.path.join(self.out_dir, "generations", gen_id)
        os.makedirs(os.path.join(gen_dir, "media"), exist_ok=True)

        try:
            screens, packaged_paths = self._package_v2_session(raw_map, defects_list or [], gen_dir)
            setup = []
            if raw_map.get("journeys"):
                history = JourneyHistory(raw_map)
                packaged_paths, setup = self._group_journeys(packaged_paths, history)

            all_defects = [d for p in packaged_paths for d in p["defects"]]
            motion_defects = sum(1 for d in all_defects if d["category"] == "motion")
            source_context = self.package_source_context(
                session_dir=self.session_dir, packaged_paths=packaged_paths,
                repo_root=self.repo_root, app_name=app_name, include_raw_instructions=self.include_raw_instructions,
                brief=brief_doc, map_doc=raw_map, state_doc=state_doc, defects_list=defects_list,
                divergences=baseline_divergences, now_override=self.now_override,
                use_snapshot=True,
            )
            packaged_media_files = sum(len(files) for _, _, files in os.walk(os.path.join(gen_dir, "media")))
            if raw_map.get("journeys"):
                rounds = self._journey_rounds(history, state_doc, packaged_paths,
                                               closing=closing or bool(state_doc.get("finalized_at")))
                state_doc = {**state_doc, "rounds": rounds}
            packaged_paths, packaged_rounds = self.build_rounds_and_enrich(packaged_paths, state_data=state_doc)
            graph_topology = GraphTopologyBuilder.build_topology(
                screens, [*setup, *packaged_paths], root_screen=root_screen
            )
            if len(graph_topology["nodes"]) != len(screens):
                raise AssertionError(
                    f"Graph topology node count ({len(graph_topology['nodes'])}) != screens_total ({len(screens)})."
                )

            published_at = utc_now_iso()
            model: dict[str, Any] = {
                "session_id": os.path.basename(self.session_dir),
                "app_name": sanitize_display_label(app_name, "Destination"),
                "platform": platform, "root_screen": root_screen,
                "discovery_sources": ["accessibility_tree", "responder_chain", "environment"],
                "generated_at": published_at,
                "screens": screens, "paths": packaged_paths, "rounds": packaged_rounds,
                "graph_topology": graph_topology,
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

            html_output = self._add_source_ui(self.render_offline_html(model), source_context, embedded=True)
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

            _write_generation_file(index_path, html_output.encode("utf-8"))
            _write_generation_file(summary_path, summary_output.encode("utf-8"))
            _write_generation_file(manifest_path, manifest_output.encode("utf-8"))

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
            return {
                "generation_id": gen_id,
                "generation_dir": gen_dir,
                "media_dir": media_dir,
                "index_html": index_path,
                "summary_md": summary_path,
                "manifest_json": manifest_path,
                "current_payload": current_payload,
                "stats": model["stats"],
            }
        except BaseException:
            if os.path.exists(gen_dir):
                shutil.rmtree(gen_dir, ignore_errors=True)
            raise

    def _prune_old_generations(self, keep_gen_id: str, *, keep_recent: int = 2) -> None:
        gens_root = os.path.join(self.out_dir, "generations")
        if not os.path.isdir(gens_root):
            return
        others = [
            name for name in os.listdir(gens_root)
            if name != keep_gen_id and name.startswith("gen-") and os.path.isdir(os.path.join(gens_root, name))
        ]
        others.sort(key=lambda name: (os.path.getmtime(os.path.join(gens_root, name)), name), reverse=True)
        for name in others[max(0, keep_recent - 1):]:
            shutil.rmtree(os.path.join(gens_root, name), ignore_errors=True)

    def commit_staged(
        self, staged: dict[str, Any], *, update_pointers: bool = True
    ) -> dict[str, Any]:
        """Atomically publish a previously staged generation via `report/current.json` and prune old generations."""
        current_json_path = os.path.join(self.out_dir, "current.json")
        gen_id = str(staged["generation_id"])
        gen_dir = str(staged["generation_dir"])
        index_path = str(staged["index_html"])
        try:
            save_json(current_json_path, staged["current_payload"])
        except BaseException:
            if os.path.exists(gen_dir) and _is_generation_safe_to_remove(current_json_path, gen_id):
                shutil.rmtree(gen_dir, ignore_errors=True)
            raise

        self._prune_old_generations(gen_id)
        resolved_pointer: str | None = None
        if update_pointers:
            resolved_pointer = self.update_convenience_pointers(staged)
        return {
            "generation_id": gen_id,
            "generation_dir": gen_dir,
            "current_json": current_json_path,
            "media_dir": staged["media_dir"],
            "index_html": index_path,
            "summary_md": staged["summary_md"],
            "manifest_json": staged["manifest_json"],
            "latest_pointer": resolved_pointer,
            "stats": staged["stats"],
        }

    def update_convenience_pointers(self, staged: dict[str, Any]) -> str | None:
        """Refresh `report/index.html`, `manifest.json`, and `latest-report.html` after atomic commits succeed."""
        index_path = str(staged["index_html"])
        self.write_latest_pointer(os.path.join(self.out_dir, "index.html"), index_path)
        write_session_manifest(self.session_dir)

        if self.latest_pointer:
            ptr_target: str | None = self.latest_pointer
        elif os.path.basename(os.path.dirname(self.session_dir)) == "runs":
            ptr_target = os.path.abspath(os.path.join(self.session_dir, "..", "..", "latest-report.html"))
        else:
            ptr_target = None

        return self.write_latest_pointer(ptr_target, index_path) if ptr_target else None

    def build(self) -> dict[str, Any]:
        """Build an immutable report generation under `report/generations/<gen_id>/` and atomically publish `report/current.json`."""
        current_json_path = os.path.join(self.out_dir, "current.json")
        with locked_file(current_json_path):
            staged = self.stage()
            return self.commit_staged(staged)


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

probe_video_stream = MediaPackager.probe_video_stream
trim_or_transcode_clip = MediaPackager.trim_or_transcode_clip
stitch_side_by_side = MediaPackager.stitch_side_by_side
compute_stitched_video_layout = MediaPackager.compute_stitched_video_layout
safe_video_dimensions = MediaPackager.safe_video_dimensions
frames_visually_differ = MediaPackager.frames_visually_differ

_load_baseline_divergences = ReportBuilder._load_baseline_divergences
package_source_context = ReportBuilder.package_source_context
render_markdown_sections = ReportBuilder.render_markdown_sections
render_defect_three_way_table = ReportBuilder.render_defect_three_way_table
inject_source_html = ReportBuilder.inject_source_html
render_summary_markdown = ReportBuilder.render_summary_markdown
render_offline_html = ReportBuilder.render_offline_html
write_latest_pointer = ReportBuilder.write_latest_pointer


def build_report(
    session_dir: str, map_path: str | None = None, out_dir: str | None = None,
    latest_pointer: str | None = None, stitch_videos: bool = True, include_raw_instructions: bool = False,
    now_override: str | None = None,
) -> dict[str, Any]:
    return ReportBuilder(
        session_dir, map_path=map_path, out_dir=out_dir, latest_pointer=latest_pointer,
        stitch_videos=stitch_videos, include_raw_instructions=include_raw_instructions,
        now_override=now_override,
    ).build()

# ---------------------------------------------------------------------------
# Per-project HTTP Byte-Range Report Hub
# ---------------------------------------------------------------------------

DEFAULT_HOST = "0.0.0.0"
PORT_RANGE_START = 41000
PORT_RANGE_SPAN = 8000
HUB_PROTOCOL_VERSION = 2
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9.+_-]+$")
GEN_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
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
    """Discovers session reports under `runs_root`, summarizes round stats, and renders the Hub UI."""

    def __init__(self, runs_root: str) -> None:
        self.runs_root = os.path.abspath(runs_root)

    @classmethod
    def _count_state_rounds(cls, state: dict[str, Any], defects: list[dict[str, Any]]) -> tuple[int, int]:
        round_ids: set[str] = set()
        refined_ids: set[str] = set()
        for entry in (state.get("rounds") if isinstance(state.get("rounds"), list) else ()):
            if not isinstance(entry, dict):
                continue
            rid = str(entry.get("round_id") or "").strip()
            if not rid:
                continue
            round_ids.add(rid)
            if isinstance(entry.get("defect_ids"), list) and entry["defect_ids"]:
                refined_ids.add(rid)
        for defect in defects:
            drid = str(defect.get("round_id") or "").strip()
            if drid:
                round_ids.add(drid)
                refined_ids.add(drid)
        return (len(round_ids), len(refined_ids))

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
                r_tot, r_ref = self._count_state_rounds(state, defects)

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
                'placeholder="Filter by session ID, destination, or platform..." autocomplete="off" />'
                f'<span id="run-count" class="filter-count">{len(run_list)} sessions</span></div>'
            )
        else:
            search_bar = ""

        return _single_pass_replace(
            _read_template("hub.html"),
            {
                "/*__HUB_CSS__*/": _page_style("hub.css"),
                "/*__HUB_JS__*/": _page_script("hub.js"),
                "{{HERO_META_HTML}}": "".join(hero_parts),
                "{{LATEST_CTA}}": '<a class="btn" href="/latest">Latest Session &rarr;</a>' if run_list else "",
                "{{SEARCH_BAR_MARKUP}}": search_bar,
                "{{ROWS_MARKUP}}": rows_markup,
                "{{RUNS_ROOT_ESCAPED}}": html.escape(self.runs_root),
                "{{HEADING_TITLE_ESCAPED}}": html.escape(heading_title),
            },
        )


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

    def _serve_file_with_ranges(
        self, file_path: str, *, head_only: bool = False,
        generation_id: str | None = None, immutable: bool = False,
    ) -> None:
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
            etag_core = f"{generation_id}:{st.st_mtime_ns:x}-{file_size:x}" if generation_id else f"{st.st_mtime_ns:x}-{file_size:x}"
            etag, last_modified = f'"{etag_core}"', self.date_time_string(st.st_mtime)
            cache_control = (
                "public, max-age=31536000, immutable"
                if (immutable and ext not in NO_STORE_EXTENSIONS)
                else "no-store"
            )
            headers = {
                "Accept-Ranges": "bytes", "ETag": etag, "Last-Modified": last_modified,
                "Cache-Control": cache_control,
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

    def _resolve_session_report_dir(self, session_id: str) -> tuple[int, str | None]:
        if "\x00" in session_id or session_id in (".", "..") or not SESSION_ID_RE.match(session_id):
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
        return (200, report_dir)

    def _resolve_run_asset(
        self, session_id: str, rel_subpath: str, *, generation_id: str | None = None
    ) -> tuple[int, str | None, str | None]:
        if "\x00" in rel_subpath:
            return (403, None, None)
        status, report_dir = self._resolve_session_report_dir(session_id)
        if status != 200 or not report_dir:
            return (status, None, None)

        raw_parts = [part for part in rel_subpath.split("/") if part]
        if any(part in (".", "..") or "\\" in part for part in raw_parts):
            return (403, None, None)

        if generation_id is not None:
            if generation_id in (".", "..") or not GEN_ID_RE.match(generation_id):
                return (403, None, None)
            try:
                active_dir = assert_within_real_root(report_dir, os.path.join(report_dir, "generations", generation_id))
            except ValueError:
                return (403, None, None)
            if not os.path.isdir(active_dir):
                return (404, None, None)
            resolved_gen: str | None = generation_id
        else:
            resolved_gen, active_dir = resolve_published_generation(report_dir)

        candidate = os.path.join(active_dir, os.path.join(*raw_parts) if raw_parts else "index.html")
        if os.path.isdir(candidate):
            candidate = os.path.join(candidate, "index.html")
        try:
            real_target = assert_within_real_root(active_dir, candidate)
        except ValueError:
            return (403, None, None)
        return (200, real_target, resolved_gen) if os.path.isfile(real_target) else (404, None, None)

    def _handle_request(self, *, head_only: bool = False) -> None:
        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        discovery = SessionDiscovery(runs_root)
        split_url = urllib.parse.urlsplit(self.path)
        raw_path = urllib.parse.unquote(split_url.path or "/")
        query_suffix = f"?{split_url.query}" if split_url.query else ""

        if raw_path == "/favicon.ico":
            self._send_bytes(204, "text/plain", b"", head_only=True, no_store=False)
            return

        if raw_path == "/__health":
            self._send_json(
                200,
                {
                    "ok": True, "pid": os.getpid(), "port": self.server.server_port,  # type: ignore[attr-defined]
                    "protocol_version": HUB_PROTOCOL_VERSION,
                    "runs_root": runs_root,
                    "state_file": getattr(self.server, "state_file", None),
                    "run_count": len(discovery.discover()),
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
            loc = f"{runs[0]['url_path']}{query_suffix}"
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
                loc = f"{prefix}{urllib.parse.quote(tail, safe='+-_.')}/{query_suffix}"
                self._send_bytes(
                    301, "text/plain; charset=utf-8", f"Moved to {loc}\n".encode("utf-8"),
                    head_only=head_only, extra_headers={"Location": loc},
                )
            return

        session_id, rel_subpath = tail.split("/", 1)
        # Immutable generation-qualified route: `/runs/<session_id>/g/<gen_id>/<rel_subpath>`
        if rel_subpath.startswith("g/"):
            gen_tail = rel_subpath[2:]
            if "/" not in gen_tail:
                gen_id = gen_tail
                if not gen_id or gen_id in (".", "..") or not GEN_ID_RE.match(gen_id):
                    self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden", head_only=head_only)
                    return
                loc = f"{prefix}{urllib.parse.quote(session_id, safe='+-_.')}/g/{urllib.parse.quote(gen_id, safe='._-')}/index.html{query_suffix}"
                self._send_bytes(
                    302, "text/plain; charset=utf-8", f"Redirecting to {loc}\n".encode("utf-8"),
                    head_only=head_only, extra_headers={"Location": loc},
                )
                return
            gen_id, gen_rel_path = gen_tail.split("/", 1)
            status, resolved, resolved_gen = self._resolve_run_asset(session_id, gen_rel_path, generation_id=gen_id)
            if status != 200 or not resolved:
                body = b"Forbidden" if status == 403 else b"Not Found"
                self._send_bytes(status, "text/plain; charset=utf-8", body, head_only=head_only)
                return
            self._serve_file_with_ranges(resolved, head_only=head_only, generation_id=resolved_gen, immutable=True)
            return

        # Mutable session alias entry: redirect once to the immutable generation-qualified URL so HTML & media never mix.
        if rel_subpath in ("", "index.html"):
            st_dir, report_dir = self._resolve_session_report_dir(session_id)
            if st_dir != 200 or not report_dir:
                body = b"Forbidden" if st_dir == 403 else b"Not Found"
                self._send_bytes(st_dir, "text/plain; charset=utf-8", body, head_only=head_only)
                return
            active_gen_id, _ = resolve_published_generation(report_dir)
            if active_gen_id:
                loc = (
                    f"{prefix}{urllib.parse.quote(session_id, safe='+-_.')}"
                    f"/g/{urllib.parse.quote(active_gen_id, safe='._-')}/index.html{query_suffix}"
                )
                self._send_bytes(
                    302, "text/plain; charset=utf-8", f"Redirecting to {loc}\n".encode("utf-8"),
                    head_only=head_only, extra_headers={"Location": loc, "Cache-Control": "no-store"},
                )
                return

        status, resolved, resolved_gen = self._resolve_run_asset(session_id, rel_subpath)
        if status != 200 or not resolved:
            body = b"Forbidden" if status == 403 else b"Not Found"
            self._send_bytes(status, "text/plain; charset=utf-8", body, head_only=head_only)
            return
        self._serve_file_with_ranges(resolved, head_only=head_only, generation_id=resolved_gen, immutable=False)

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
        if int(payload.get("protocol_version") or 0) != HUB_PROTOCOL_VERSION:
            return None
        if os.path.realpath(str(payload.get("runs_root", ""))) != os.path.realpath(runs_root):
            return None
        return payload

    def _running_payload(
        self, pid: int, port: int, health: dict[str, Any],
        *, session_id: str | None = None, reused: bool | None = None, log_file: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "running": True, "pid": pid, "port": port, "protocol_version": HUB_PROTOCOL_VERSION,
            "runs_root": self.runs_root, "state_file": self.state_file,
            "run_count": health.get("run_count", 0),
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
        if match_requested_port and self.port is not None and self.port != 0 and self.port != old_port:
            return None
        health = self.probe_health("127.0.0.1", old_port, self.runs_root)
        if health is None or health.get("pid") != old_pid or health.get("port") != old_port:
            return None
        return self._running_payload(old_pid, old_port, health, session_id=session_id, reused=reused)

    def run_foreground(self) -> int:
        """Run the foreground HTTP server until SIGINT/SIGTERM."""
        os.makedirs(self.runs_root, exist_ok=True)
        bind_port = self.port if self.port is not None else self.default_port_for(self.runs_root)
        try:
            httpd = ThreadingHTTPServer(
                (self.host, bind_port), RangeHTTPRequestHandler, runs_root=self.runs_root, state_file=self.state_file
            )
        except OSError:
            if self.port is not None and self.port != 0:
                raise
            httpd = ThreadingHTTPServer(
                (self.host, 0), RangeHTTPRequestHandler, runs_root=self.runs_root, state_file=self.state_file
            )
        save_json(self.state_file, {
            "pid": os.getpid(), "host": self.host, "port": int(httpd.server_port),
            "protocol_version": HUB_PROTOCOL_VERSION,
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

    @staticmethod
    def _terminate_child(proc: subprocess.Popen[Any]) -> None:
        if proc.poll() is not None:
            return
        with suppress(OSError):
            proc.terminate()
        with suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=1.0)
            return
        with suppress(OSError):
            proc.kill()
        with suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=1.0)

    @classmethod
    def _verify_owned_process(
        cls, pid: int, port: int | None, runs_root: str, *, expected_state_file: str | None = None
    ) -> bool:
        """Verify that live `pid` is actually an auto-refine report hub server bound to exact `runs_root`."""
        real_root = os.path.realpath(runs_root)
        if isinstance(port, int) and port > 0:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/__health", method="GET")
            try:
                with urllib.request.urlopen(req, timeout=0.35) as resp:
                    if resp.status == 200:
                        payload = json.loads(resp.read().decode("utf-8"))
                        state_ok = True
                        if expected_state_file and payload.get("state_file"):
                            state_ok = os.path.realpath(str(payload["state_file"])) == os.path.realpath(expected_state_file)
                        if (
                            isinstance(payload, dict)
                            and payload.get("ok") is True
                            and payload.get("pid") == pid
                            and os.path.realpath(str(payload.get("runs_root") or "")) == real_root
                            and state_ok
                        ):
                            return True
            except (OSError, urllib.error.URLError, ValueError):
                pass
        return False

    def ensure_running(self, *, session_id: str | None = None, wait_timeout: float = 5.0) -> dict[str, Any]:
        """Ensure a single background streaming server is running for `self.runs_root`."""
        os.makedirs(self.runs_root, exist_ok=True)
        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        with locked_file(self.state_file + ".startup"):
            live = self._probe_recorded(session_id=session_id, reused=True, match_requested_port=True)
            if live is not None:
                return live

            if self.port != 0:
                probe_port = self.port if self.port is not None else self.default_port_for(self.runs_root)
                health = self.probe_health("127.0.0.1", probe_port, self.runs_root)
                if health is not None and isinstance(health.get("pid"), int):
                    live_pid = int(health["pid"])
                    save_json(self.state_file, {
                        "pid": live_pid, "host": self.host, "port": probe_port,
                        "protocol_version": HUB_PROTOCOL_VERSION,
                        "runs_root": self.runs_root, "started_at": utc_now_iso(),
                    })
                    return self._running_payload(live_pid, probe_port, health, session_id=session_id, reused=True)

            # Stop a previous recorded server ONLY when its process identity is positively verified.
            # Preserve any state file referencing an unverified live process unless replacement succeeds.
            prev_state = _load_json_safe(self.state_file)
            prev_state_bytes: bytes | None = None
            if os.path.isfile(self.state_file):
                with suppress(OSError):
                    with open(self.state_file, "rb") as fh:
                        prev_state_bytes = fh.read()

            prev_pid = prev_state.get("pid") if prev_state else None
            prev_port = prev_state.get("port") if prev_state else None
            preserve_prev_state = False
            if prev_state and isinstance(prev_pid, int) and self.is_pid_alive(prev_pid):
                same_root = os.path.realpath(str(prev_state.get("runs_root") or "")) == self.runs_root
                if same_root and self._verify_owned_process(
                    prev_pid, prev_port if isinstance(prev_port, int) else None, self.runs_root,
                    expected_state_file=self.state_file,
                ):
                    stop_res = self.stop(timeout=2.0)
                    if not stop_res.get("stopped") and self.is_pid_alive(prev_pid):
                        raise RuntimeError(
                            f"Refusing to start replacement report server: previous owned PID {prev_pid} did not terminate."
                        )
                else:
                    preserve_prev_state = True
            else:
                with suppress(OSError):
                    os.unlink(self.state_file)

            cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "autorefine.py"))
            log_path = self.default_log_path(self.state_file)
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            cmd = [
                sys.executable, "-B", cli, "report", "serve", "--runs-root", self.runs_root,
                "--host", self.host, "--state-file", self.state_file,
            ]
            if self.port is not None:
                cmd.extend(["--port", str(self.port)])

            proc = start_background_process(cmd, log_path)
            deadline = time.monotonic() + wait_timeout
            while time.monotonic() < deadline and proc.poll() is None:
                cur_state = _load_json_safe(self.state_file)
                if cur_state.get("pid") == proc.pid and isinstance(cur_state.get("port"), int) and cur_state["port"] > 0:
                    live_port = int(cur_state["port"])
                    live_health = self.probe_health("127.0.0.1", live_port, self.runs_root, timeout=0.35)
                    if live_health is not None and live_health.get("pid") == proc.pid:
                        return self._running_payload(
                            proc.pid, live_port, live_health, session_id=session_id, reused=False, log_file=log_path
                        )
                time.sleep(0.05)

            self._terminate_child(proc)
            cur_after_term = _load_json_safe(self.state_file)
            if preserve_prev_state and prev_state_bytes is not None:
                if not os.path.exists(self.state_file) or cur_after_term.get("pid") == proc.pid:
                    with suppress(OSError):
                        atomic_write_bytes(self.state_file, prev_state_bytes)
            elif cur_after_term.get("pid") == proc.pid:
                with suppress(OSError):
                    os.unlink(self.state_file)
            raise RuntimeError(
                f"Failed to start autorefine.py report serve on {self.host} within {wait_timeout}s; check {log_path}"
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
        """Stop the per-project server recorded in `self.state_file` after verifying process ownership and exit."""
        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        with locked_file(self.state_file + ".startup"):
            state = _load_json_safe(self.state_file)
            pid = state.get("pid")
            port = state.get("port")
            if not isinstance(pid, int):
                return {"stopped": False, "reason": "not_running", "state_file": self.state_file}
            if not self.is_pid_alive(pid):
                if _load_json_safe(self.state_file).get("pid") == pid:
                    with suppress(OSError):
                        os.unlink(self.state_file)
                return {"stopped": False, "reason": "stale_state_removed", "pid": pid, "state_file": self.state_file}
            if not self._verify_owned_process(
                pid, port if isinstance(port, int) else None, self.runs_root, expected_state_file=self.state_file
            ):
                return {"stopped": False, "reason": "unverified_process_identity", "pid": pid, "state_file": self.state_file}

            with suppress(OSError):
                os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and self.is_pid_alive(pid):
                time.sleep(0.05)
            if self.is_pid_alive(pid):
                with suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
                kill_deadline = time.monotonic() + min(1.0, max(0.05, timeout))
                while time.monotonic() < kill_deadline and self.is_pid_alive(pid):
                    time.sleep(0.02)
            if self.is_pid_alive(pid):
                return {"stopped": False, "reason": "terminate_failed", "pid": pid, "state_file": self.state_file}
            if _load_json_safe(self.state_file).get("pid") == pid:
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


class InvalidMapError(ValueError):
    """Raised when `exploration_map.json` fails validation, so the session cannot be finalized."""

    def __init__(self, validation: dict[str, Any]) -> None:
        super().__init__("exploration_map.json failed validation")
        self.validation = validation


def finalize_session(state_path: str, *, now: str | None, serve: bool, host: str, port: int | None) -> dict[str, Any]:
    """Validate map, build offline report, bank baseline, and mark `state.json` finalized with one frozen clock."""
    session_dir = os.path.dirname(os.path.abspath(state_path))
    session_id, runs_root = os.path.basename(session_dir), os.path.dirname(session_dir)
    map_path = os.path.join(session_dir, "exploration_map.json")
    brief_path = os.path.join(session_dir, "brief.json")
    defects_path = os.path.join(session_dir, "defects.json")
    effective_now = now if now is not None else utc_now_iso()

    state = SessionController(state_path).reconcile_progress(effective_now, finalizing=True)
    evaluation = evaluate_state(state, effective_now, for_wave=True, session_dir=session_dir)
    completion_status = evaluation.get("completion_status") or ("complete" if evaluation["action"] == "wrap_up" else "in_progress")
    finalized_at = str(evaluation.get("now") or effective_now)

    builder: ReportBuilder | None = None
    staged_report: dict[str, Any] | None = None
    map_summary = None
    if os.path.isfile(map_path):
        validation = validate_map(map_path)
        if not validation.get("valid"):
            raise InvalidMapError(validation)
        builder = ReportBuilder(session_dir, map_path=map_path, now_override=effective_now)
        staged_report = builder.stage(closing=True)
        map_summary = summarize_map(map_path)

    raw_beh_summary = (map_summary or {}).get("behaviors")
    behavior_summary = raw_beh_summary if (isinstance(raw_beh_summary, dict) and raw_beh_summary.get("total", 0) > 0) else None
    defect_summary = summarize_defects(defects_path) if os.path.isfile(defects_path) else None

    # Validate and prepare baseline before publishing report or marking state.json finalized.
    prepared_baseline_store: BaselineStore | None = None
    prepared_baseline_payload: dict[str, Any] | None = None
    prepared_baseline_proj: str | None = None
    try:
        if os.path.isfile(brief_path):
            brief = load_json(brief_path)
            dest = brief.get("destination") or {}
            if dest.get("project_path") and (dest.get("target") or dest.get("name")) and dest.get("platform"):
                b_path = resolve_baseline_path(
                    str(dest["project_path"]),
                    str(dest.get("target") or dest.get("name")),
                    str(dest["platform"]),
                )
                prepared_baseline_store = BaselineStore(b_path)
                prepared_baseline_payload = prepared_baseline_store.prepare_bank(
                    session_dir, brief, completed=(completion_status == "complete"), updated_at=finalized_at
                )
                prepared_baseline_proj = str(dest["project_path"])
    except BaseException:
        if staged_report is not None and os.path.exists(staged_report["generation_dir"]):
            shutil.rmtree(staged_report["generation_dir"], ignore_errors=True)
        raise

    report_payload = (
        builder.commit_staged(staged_report, update_pointers=True)
        if (builder is not None and staged_report is not None)
        else None
    )

    baseline_payload = baseline_ref = None
    if prepared_baseline_store is not None and prepared_baseline_payload is not None:
        baseline_payload = prepared_baseline_store.commit_prepared_bank(prepared_baseline_payload)
        b_path = baseline_payload["baseline_path"]
        baseline_ref = (
            os.path.relpath(b_path, prepared_baseline_proj).replace(os.sep, "/")
            if (prepared_baseline_proj and os.path.isdir(prepared_baseline_proj))
            else b_path
        )

    state["finalized_at"], state["final_completion_status"] = finalized_at, completion_status
    save_json(state_path, state)

    server_payload = ensure_server(runs_root, host=host, port=port, session_id=session_id) if (serve and report_payload is not None) else None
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
        **({"quality_summary": map_summary["quality"]} if map_summary and map_summary["quality"]["total"] else {}),
        **({"defect_summary": defect_summary} if defect_summary is not None else {}),
        **({"baseline": {"baseline_path": baseline_payload["baseline_path"], "completed": baseline_payload["completed"]}} if baseline_payload is not None else {}),
    }

# ---------------------------------------------------------------------------
# CLI subcommand handlers (`autorefine.py report ...`)
# ---------------------------------------------------------------------------


def build_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autorefine.py report build",
        description=(
            "Publish an offline HTML comparison and Markdown summary from the session map,\n"
            "defects and captured media. Write report/generations/<id>/ before switching\n"
            "report/current.json atomically and refreshing the index.html redirect.\n"
            "The JSON result includes index_html, summary_md, media_dir and stats.\n"
            "Invalid inputs or a failed build exit 2."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Example:\n  python3 %(prog)s --session-dir "$session_dir"',
    )
    parser.add_argument("--session-dir", required=True, help="Session directory containing exploration_map.json.")
    parser.add_argument("--map", default=None, help="Optional override path to exploration_map.json.")
    parser.add_argument("--out-dir", default=None, help="Output report directory (default: <session_dir>/report).")
    parser.add_argument(
        "--latest-pointer",
        default=None,
        help="Override the latest-report.html redirect above the runs directory.",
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

    try:
        result = build_report(
            session_dir=args.session_dir,
            map_path=args.map,
            out_dir=args.out_dir,
            latest_pointer=args.latest_pointer,
            stitch_videos=not args.no_video_stitch,
            include_raw_instructions=args.include_raw_instructions,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"Error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0


def _build_serve_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autorefine.py report", description="Auto-refine per-project streaming report server")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, summary, details, options in (
        ("ensure", "Start or reuse the background report hub.",
         "Print the hub and session URLs. Use --json to check whether a server was reused.",
         '--session "$session_id" --json'),
        ("serve", "Serve reports in the foreground with HTTP byte ranges.",
         "Write the PID and port to server.json. Stop with Ctrl+C or report stop.",
         "--host 127.0.0.1"),
        ("status", "Check the report hub without starting it.",
         "Read running in the JSON response. A stopped server also exits 0.", "--json"),
        ("stop", "Stop the verified report hub for this project.",
         "Read stopped and reason in the JSON response. An absent server also exits 0.", "--json"),
    ):
        p = add_command(sub, name, summary, details, example=f"--runs-root .auto-refine/runs {options}")
        p.add_argument("--runs-root", required=True, help="Use the directory containing <session_id>/report/ bundles.")
        p.add_argument("--state-file", default=None, help="Override server.json in the parent of --runs-root.")
        if name in ("ensure", "serve"):
            p.add_argument("--host", default=DEFAULT_HOST,
                           help="Bind a new server to this address (default: %(default)s, all interfaces). Use 127.0.0.1 for local access.")
            p.add_argument("--port", type=int, default=None,
                           help="Set the listening port. Omit for the project default or use 0 for an available port.")
        if name in ("ensure", "status"):
            p.add_argument("--session", default=None, help="Include a direct URL for this session ID in the JSON output.")
        if name in ("ensure", "status", "stop"):
            p.add_argument("--json", action="store_true", help="Print machine-readable JSON instead of a text summary.")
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
        "  stop    Stop the running report hub\n\n"
        "Use python3 autorefine.py report <command> --help for options and examples.\n"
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
