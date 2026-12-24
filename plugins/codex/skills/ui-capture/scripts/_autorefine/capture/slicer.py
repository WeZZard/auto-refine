"""Decoded video frame table, probe-bounded audit scheduling, and fixed-FPS PNG slicing (Layer 1)."""

from __future__ import annotations

import bisect
from dataclasses import dataclass
import json
import math
import os
import re
import shutil
import subprocess
from typing import Any, Iterator, Mapping, Sequence

from _autorefine.capture.integrity import RunManifestStore
from _autorefine.common import link_or_copy_file, load_json, normalize_case_id, save_json

_STRICT_INT_RE = re.compile(r"^[+-]?[0-9]+$")


def _parse_strict_exit_code(raw: Any) -> int | None:
    """Parse an integer exit code strictly without truncating floats or allowing overflow."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"Boolean exit_code is not allowed: {raw!r}")
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and _STRICT_INT_RE.match(raw.strip()):
        return int(raw.strip())
    raise ValueError(f"Invalid non-integer exit_code: {raw!r}")


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _validate_fps(fps: float) -> float:
    rate = float(fps)
    if not math.isfinite(rate) or rate <= 0.0:
        raise ValueError(f"fps must be positive, got {fps!r}")
    return rate


def _reset_dir(path: str) -> None:
    if os.path.exists(path):
        shutil.rmtree(path)
    os.makedirs(path, exist_ok=True)


_normalize_case_id = normalize_case_id


def _run_ffmpeg_select(
    video_path: str, out_dir: str, prefix: str, select_expr: str,
    start_number: int, expected_count: int, err_label: str,
) -> list[str]:
    _reset_dir(out_dir)
    subprocess.check_call([
        "ffmpeg", "-y", "-v", "error", "-i", video_path, "-vf", f"select='{select_expr}',setpts=N",
        "-fps_mode", "passthrough", "-start_number", str(start_number), os.path.join(out_dir, f"{prefix}%05d.png"),
    ])
    extracted = sorted(fn for fn in os.listdir(out_dir) if fn.startswith(prefix) and fn.endswith(".png"))
    if len(extracted) != expected_count:
        raise RuntimeError(f"{err_label} for {video_path}: expected {expected_count}, got {len(extracted)}")
    return [os.path.join(out_dir, fn) for fn in extracted]


def _resolve_portable_frame_rel_path(frame: dict[str, Any], old_run_dir: str) -> str:
    raw_rel = frame.get("rel_path")
    if isinstance(raw_rel, str) and raw_rel.strip():
        candidate = raw_rel.strip().replace("\\", "/")
    else:
        raw_path = str(frame.get("path") or "").strip().replace("\\", "/")
        if not raw_path:
            raise ValueError("Frame entry is missing both 'rel_path' and 'path'.")
        old_prefix = old_run_dir.strip().replace("\\", "/").rstrip("/")
        if old_prefix and raw_path.startswith(old_prefix + "/"):
            candidate = raw_path[len(old_prefix) + 1 :]
        elif "/slices/" in raw_path:
            candidate = "slices/" + raw_path.split("/slices/", 1)[1]
        elif raw_path.startswith("slices/") or not raw_path.startswith("/"):
            candidate = raw_path
        else:
            raise ValueError(f"Cannot derive relative path inside run_dir from {raw_path!r}")

    if candidate.startswith("/") or ":" in candidate.split("/", 1)[0]:
        raise ValueError(f"Unsafe absolute relative frame path: {candidate!r}")
    parts = [part for part in candidate.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"Unsafe traversal in frame path: {candidate!r}")
    return "/".join(parts)


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DecodedFrameRow:
    """Immutable decoded video frame row supporting read-only dictionary-style lookups."""

    index: int
    pts_sec: float
    pict_type: str = "?"

    def __getitem__(self, key: str) -> Any:
        if key == "index":
            return self.index
        if key == "pts_sec":
            return self.pts_sec
        if key == "pict_type":
            return self.pict_type
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self) -> tuple[str, ...]:
        return ("index", "pts_sec", "pict_type")

    def items(self) -> tuple[tuple[str, Any], ...]:
        return (("index", self.index), ("pts_sec", self.pts_sec), ("pict_type", self.pict_type))

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return 3


class VideoFrameTable:
    """Immutable decoded video frame metadata, fixed-FPS grid lookup, window planning, and ffmpeg slicing."""

    def __init__(self, rows: Sequence[Mapping[str, Any]], *, video_path: str | None = None) -> None:
        self._rows: tuple[DecodedFrameRow, ...] = tuple(
            row if isinstance(row, DecodedFrameRow) else DecodedFrameRow(
                index=int(row["index"]),
                pts_sec=float(row["pts_sec"]),
                pict_type=str(row.get("pict_type", "?")),
            )
            for row in rows
        )
        self._pts_list: tuple[float, ...] = tuple(row.pts_sec for row in self._rows)
        self._video_path = video_path

    @property
    def rows(self) -> tuple[DecodedFrameRow, ...]:
        return self._rows

    @property
    def pts_list(self) -> tuple[float, ...]:
        return self._pts_list

    @property
    def video_path(self) -> str | None:
        return self._video_path

    def plan_window_frames(self, start_frame_idx: int, end_frame_idx: int, fps: float) -> list[dict[str, Any]]:
        """Plan fixed-FPS grid slots using this table's cached immutable timestamps."""
        return self.plan_fixed_fps_window_frames(
            self._rows, start_frame_idx, end_frame_idx, fps, pts_list=self._pts_list
        )

    @classmethod
    def from_video(cls, video_path: str) -> VideoFrameTable:
        return cls(cls.read_decoded_frame_table(video_path), video_path=video_path)

    @classmethod
    def read_decoded_frame_table(cls, video_path: str) -> list[dict[str, Any]]:
        """Read ordered 1-to-1 decoded frame metadata (`index`, `pts_sec`, `pict_type`) via ffprobe."""
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "frame=pts_time,pict_type", "-of", "csv=p=0", video_path,
            ],
            text=True,
        )
        table: list[dict[str, Any]] = []
        for line in out.splitlines():
            raw = line.strip()
            if not raw:
                continue
            parts = [part.strip() for part in raw.split(",")]
            pts_tok = parts[0] if parts else ""
            if not pts_tok or pts_tok.upper() == "N/A":
                continue
            pict_type = parts[1] if len(parts) > 1 and parts[1] else "?"
            table.append({"index": len(table), "pts_sec": float(pts_tok), "pict_type": pict_type})
        return table

    @classmethod
    def map_time_to_frame_index(cls, time_sec: float, fps: float) -> int:
        """Map continuous video time `time_sec >= 0` onto the 0-based fixed-FPS grid index."""
        rate = _validate_fps(fps)
        return max(0, int(math.floor(max(0.0, float(time_sec)) * rate + 1e-6)))

    @classmethod
    def lookup_coded_index_at_grid_frame(cls, pts_list: Sequence[float], frame_index: int, fps: float) -> int:
        """Return the latest decoded frame index active at 0-based grid slot `frame_index`."""
        if not pts_list:
            raise ValueError("Cannot lookup coded index in empty pts_list")
        rate = _validate_fps(fps)
        grid_time = max(0, int(frame_index)) / rate + 1e-6
        idx = bisect.bisect_right(pts_list, grid_time) - 1
        return max(0, min(len(pts_list) - 1, idx))

    @classmethod
    def plan_fixed_fps_window_frames(
        cls, frame_table: Sequence[dict[str, Any]], start_frame_idx: int, end_frame_idx: int, fps: float,
        *, pts_list: Sequence[float] | None = None,
    ) -> list[dict[str, Any]]:
        """Plan 0-based fixed-FPS grid slots `[start_frame_idx .. end_frame_idx]` mapped to coded frames."""
        if not frame_table:
            raise ValueError("Cannot plan frames on empty frame_table")
        rate = _validate_fps(fps)
        if end_frame_idx < start_frame_idx:
            raise ValueError(f"end_frame_idx ({end_frame_idx}) must be >= start_frame_idx ({start_frame_idx})")

        start_n = max(0, int(start_frame_idx))
        end_n = max(start_n, int(end_frame_idx))
        resolved_pts = pts_list if pts_list is not None else tuple(float(row["pts_sec"]) for row in frame_table)
        seen_coded: set[int] = set()
        planned: list[dict[str, Any]] = []

        for frame_n in range(start_n, end_n + 1):
            cidx = cls.lookup_coded_index_at_grid_frame(resolved_pts, frame_n, rate)
            is_hold = cidx in seen_coded
            seen_coded.add(cidx)
            row = frame_table[cidx]
            planned.append({
                "frame_index": frame_n, "filename": f"frame_{frame_n:05d}.png", "coded_index": cidx,
                "pts_sec": round(frame_n / rate, 6), "coded_pts_sec": round(float(row["pts_sec"]), 6),
                "pict_type": str(row["pict_type"]), "is_hold_frame": is_hold,
            })
        return planned

    @classmethod
    def round_window_to_frame_indices(
        cls, frame_table: list[dict[str, Any]], target_start_pts: float, target_end_pts: float,
        close_pts: float | None = None,
    ) -> tuple[int, int]:
        """Round continuous `[target_start_pts, target_end_pts]` onto real coded frame indices."""
        if not frame_table:
            raise ValueError("Cannot round window onto empty frame_table")
        count = len(frame_table)
        pts_list = [float(row["pts_sec"]) for row in frame_table]
        start_i = max(0, min(count - 1, bisect.bisect_right(pts_list, target_start_pts) - 1))
        end_j = bisect.bisect_left(pts_list, target_end_pts)
        if end_j >= count:
            end_j = count - 1
        elif close_pts is not None and end_j > start_i and pts_list[end_j] > close_pts:
            end_j -= 1
        return (start_i, max(start_i, end_j))

    @classmethod
    def deduplicate_static_hold_frames(cls, frames_meta: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Collapse contiguous runs of `>= 3` identical `coded_index` frames to first/last boundaries."""
        runs: list[list[dict[str, Any]]] = []
        for entry in frames_meta:
            cidx = entry.get("coded_index")
            if runs and cidx is not None and runs[-1][0].get("coded_index") == cidx:
                runs[-1].append(entry)
            else:
                runs.append([entry])

        deduped: list[dict[str, Any]] = []
        for run in runs:
            if len(run) >= 3:
                deduped.append({**run[0], "hold_frame_count": len(run), "collapsed_hold_frames": len(run) - 2})
                deduped.append(dict(run[-1]))
            else:
                deduped.extend(dict(item) for item in run)
        return deduped

    @classmethod
    def extract_frame_slice(cls, video_path: str, out_dir: str, start_idx: int, end_idx: int) -> list[str]:
        """Extract exact coded frames `[start_idx .. end_idx]` (0-based inclusive) 1-to-1."""
        if end_idx < start_idx:
            raise ValueError(f"end_idx ({end_idx}) must be >= start_idx ({start_idx})")
        return _run_ffmpeg_select(
            video_path, out_dir, "frame_", f"between(n\\,{start_idx}\\,{end_idx})",
            start_idx + 1, end_idx - start_idx + 1, f"Slice extraction count mismatch for [{start_idx}..{end_idx}]",
        )

    @classmethod
    def extract_fixed_fps_window_slice(
        cls, video_path: str, out_dir: str, frame_table: list[dict[str, Any]],
        start_frame_idx: int, end_frame_idx: int, fps: float,
    ) -> list[dict[str, Any]]:
        """Extract unique coded frames for 0-based fixed-FPS grid slots into `out_dir/frame_<n:05d>.png`."""
        planned = cls.plan_fixed_fps_window_frames(frame_table, start_frame_idx, end_frame_idx, fps)
        _reset_dir(out_dir)

        coded_indices = [int(entry["coded_index"]) for entry in planned]
        min_coded, max_coded = min(coded_indices), max(coded_indices)
        coded_dir = os.path.join(out_dir, "_coded")
        extracted_paths = cls.extract_frame_slice(video_path, coded_dir, min_coded, max_coded)
        coded_by_idx = {min_coded + offset: path for offset, path in enumerate(extracted_paths)}

        placed: dict[int, str] = {}
        frames_meta: list[dict[str, Any]] = []
        for entry in planned:
            cidx = int(entry["coded_index"])
            dst_path = os.path.join(out_dir, str(entry["filename"]))
            if cidx not in placed:
                os.replace(coded_by_idx[cidx], dst_path)
                placed[cidx] = dst_path
            else:
                link_or_copy_file(placed[cidx], dst_path)
            frames_meta.append({"path": dst_path, **entry})

        shutil.rmtree(coded_dir, ignore_errors=True)
        return frames_meta

    @classmethod
    def extract_coded_frame_set(
        cls, video_path: str, out_dir: str, coded_indices: list[int] | set[int]
    ) -> dict[int, str]:
        """Decode an arbitrary set of 0-based coded frame indices in a single `ffmpeg` pass."""
        sorted_idx = sorted({int(idx) for idx in coded_indices if int(idx) >= 0})
        if not sorted_idx:
            return {}

        runs: list[tuple[int, int]] = []
        run_start = run_prev = sorted_idx[0]
        for idx in sorted_idx[1:]:
            if idx == run_prev + 1:
                run_prev = idx
            else:
                runs.append((run_start, run_prev))
                run_start = run_prev = idx
        runs.append((run_start, run_prev))

        select_expr = "+".join(f"eq(n\\,{a})" if a == b else f"between(n\\,{a}\\,{b})" for a, b in runs)
        extracted = _run_ffmpeg_select(
            video_path, out_dir, "pool_", select_expr, 1, len(sorted_idx), "Coded frame pool count mismatch"
        )
        return dict(zip(sorted_idx, extracted))


class CaseSlicer:
    """Normalizes manifest cases, schedules probe-bounded audit jobs, and slices run artifacts."""

    def __init__(self, run_dir: str) -> None:
        self.run_dir = os.path.abspath(run_dir)

    @classmethod
    def parse_probe_jsonl(cls, log_text: str) -> dict[str, Any]:
        """Parse AutoRefineContinuityProbe JSONL events into closed windows and signals."""
        probe_init: dict[str, Any] | None = None
        windows: list[dict[str, Any]] = []
        signal_changes: list[dict[str, Any]] = []

        for raw in log_text.splitlines():
            stripped = raw.strip()
            if not stripped:
                continue
            ev = json.loads(stripped)
            etype = ev.get("type")
            if etype == "probe_init":
                probe_init = ev
            elif etype == "window_end":
                windows.append(ev)
            elif etype == "signal_change":
                signal_changes.append(ev)
        return {"probe_init": probe_init, "windows": windows, "signal_changes": signal_changes}

    @classmethod
    def is_micro_update_only_window(
        cls, w: dict[str, Any], window_signals: list[dict[str, Any]], min_update_window_sec: float = 0.02
    ) -> bool:
        """Return True only for spurious 1-tick `update`-only micro-windows."""
        if [str(r) for r in (w.get("reasons") or [])] != ["update"]:
            return False
        if any(int(w.get(key, 0)) != 0 for key in ("max_touches", "max_gestures", "max_scrolls")):
            return False

        wid = w.get("window_id")
        for sc in window_signals:
            if "window_id" not in sc or (wid is not None and int(sc.get("window_id", -1)) == int(wid)):
                return False

        start_media = float(w.get("start_media_time", 0.0))
        end_media = float(w.get("end_media_time", start_media))
        return max(0.0, end_media - start_media) < (float(min_update_window_sec) - 1e-9)

    @classmethod
    def split_extreme_window(
        cls, start_idx: int, end_idx: int, hard_max_frames: int = 120, overlap_frames: int = 2
    ) -> list[tuple[int, int]]:
        """Keep normal animations unbroken; split only extreme windows with seam overlap."""
        if end_idx - start_idx + 1 <= hard_max_frames or hard_max_frames <= overlap_frames:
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

    @classmethod
    def schedule_audit_jobs(
        cls, items: list[dict[str, Any]], target_frames_per_job: int = 80,
        max_cases_per_job: int = 10, heavy_window_frames: int = 40,
    ) -> list[dict[str, Any]]:
        """Pack audit items into balanced jobs using workload-aware First-Fit Decreasing."""
        jobs: list[dict[str, Any]] = []
        grouped: dict[str, list[dict[str, Any]]] = {"continuity_check": [], "visual_check": []}
        for item in items:
            grouped.setdefault(str(item.get("check_type", "visual_check")), []).append(item)

        def _emit_job(check_type: str, batch_items: list[dict[str, Any]], dedicated: bool) -> None:
            idx = len(jobs) + 1
            jobs.append({
                "job_index": idx, "job_id": f"job_{idx:03d}_{check_type}", "check_type": check_type,
                "dedicated_heavy_window": dedicated, "total_frames": sum(int(it["frame_count"]) for it in batch_items),
                "case_ids": sorted({str(it["case_id"]) for it in batch_items}), "items": batch_items,
            })

        for check_type in ("continuity_check", "visual_check"):
            bucket = grouped.get(check_type, [])
            for item in bucket:
                if int(item["frame_count"]) >= heavy_window_frames:
                    _emit_job(check_type, [item], True)

            light_items = [it for it in bucket if int(it["frame_count"]) < heavy_window_frames]
            light_items.sort(key=lambda x: (-int(x["frame_count"]), str(x["case_id"])))
            bins: list[dict[str, Any]] = []
            for item in light_items:
                frame_count, case_id = int(item["frame_count"]), str(item["case_id"])
                target_bin = next(
                    (
                        b for b in bins
                        if b["frames"] + frame_count <= target_frames_per_job
                        and len(b["cases"] | {case_id}) <= max_cases_per_job
                    ),
                    None,
                )
                if target_bin is not None:
                    target_bin["items"].append(item)
                    target_bin["frames"] += frame_count
                    target_bin["cases"].add(case_id)
                else:
                    bins.append({"items": [item], "frames": frame_count, "cases": {case_id}})
            for b in bins:
                _emit_job(check_type, b["items"], False)
        return jobs

    @classmethod
    def is_failed_manifest_case(cls, item: dict[str, Any]) -> bool:
        status_low = str(item.get("status") or "").strip().lower()
        if status_low == "failed" or bool(item.get("failure_reason")) or item.get("integrity_verified") is False:
            return True
        try:
            exit_code = _parse_strict_exit_code(item.get("exit_code"))
        except (TypeError, ValueError, OverflowError):
            return True
        return exit_code is not None and exit_code != 0

    @classmethod
    def pick_settled_indices(
        cls, frame_table: Sequence[dict[str, Any]], covered_ranges: list[tuple[int, int]],
        probe_init_pts: float | None = None, window_pts_ranges: list[tuple[float, float]] | None = None,
        min_idle_gap_sec: float = 0.20, *, pts_list: Sequence[float] | None = None,
    ) -> list[int]:
        count = len(frame_table)
        if count <= 1:
            return [0] if count == 1 else []
        resolved_pts = pts_list if pts_list is not None else tuple(float(row["pts_sec"]) for row in frame_table)

        if covered_ranges:
            first_s = max(0, min(count - 1, covered_ranges[0][0]))
            last_e = max(0, min(count - 1, covered_ranges[-1][1]))
            launch_guard = (probe_init_pts + 0.40) if probe_init_pts is not None else 0.0
            pre = [idx for idx in range(first_s) if resolved_pts[idx] > launch_guard]
            picks = {pre[-1] if pre else first_s, last_e}

            pts_ranges = window_pts_ranges or []
            for (_start, end_t), (next_t, _end) in zip(pts_ranges, pts_ranges[1:]):
                if float(next_t) - float(end_t) < min_idle_gap_sec:
                    continue
                mid_t = 0.5 * (float(end_t) + float(next_t))
                interior = [k for k, pt in enumerate(resolved_pts) if (float(end_t) + 0.02) < pt < (float(next_t) - 0.02)]
                if interior:
                    best = min(interior, key=lambda k: abs(resolved_pts[k] - mid_t))
                else:
                    best = max(0, min(count - 1, bisect.bisect_right(resolved_pts, mid_t) - 1))
                picks.add(best)
            return sorted(picks)

        if probe_init_pts is not None:
            interior = [k for k, pt in enumerate(resolved_pts) if (probe_init_pts + 0.50) < pt < (resolved_pts[-1] - 0.50)]
            if interior and len(interior) <= 3:
                return interior
            pts_src = interior or (list(range(1, count - 1)) if count >= 3 else [count // 2])
            return sorted({pts_src[0], pts_src[len(pts_src) // 2], pts_src[-1]})
        return sorted({0, count // 2, count - 1})

    @classmethod
    def require_target_fps(cls, meta_path: str, case_id: str) -> tuple[dict[str, Any], float]:
        if not os.path.isfile(meta_path):
            raise ValueError(f"Missing recording_meta.json for case {case_id}: {meta_path}")
        rec_meta = load_json(meta_path)
        raw_fps = rec_meta.get("target_fps")
        is_valid = (
            not isinstance(raw_fps, bool) and isinstance(raw_fps, (int, float))
            and math.isfinite(float(raw_fps)) and float(raw_fps) > 0.0
        )
        if not is_valid:
            raise ValueError(f"Missing or invalid target_fps in {meta_path}: {raw_fps!r}")
        return rec_meta, float(raw_fps)

    def discover_cases(self, manifest: dict[str, Any] | None) -> list[dict[str, Any]]:
        if manifest is not None:
            return [
                item for item in (manifest.get("cases") or [])
                if isinstance(item, dict) and _normalize_case_id(item.get("case_id")) and not self.is_failed_manifest_case(item)
            ]

        cases_root = os.path.join(self.run_dir, "cases")
        if not os.path.isdir(cases_root):
            return []
        discovered: list[dict[str, Any]] = []
        for entry in sorted(os.listdir(cases_root)):
            entry_dir = os.path.join(cases_root, entry)
            if not os.path.isdir(entry_dir) or not os.path.isfile(os.path.join(entry_dir, "video.mp4")):
                continue
            probe_file = os.path.join(entry_dir, "probe.jsonl")
            discovered.append({
                "case_id": entry, "video": os.path.join("cases", entry, "video.mp4"),
                "recording_meta": os.path.join("cases", entry, "recording_meta.json"),
                "probe_log": os.path.join("cases", entry, "probe.jsonl") if os.path.isfile(probe_file) else None,
            })
        return discovered

    def _extract_settled_grid_frames(
        self, video_path: str, out_dir: str, frame_table: list[dict[str, Any]], indices: list[int],
        target_fps: float, *, skip_extract: bool = False, coded_pool: dict[int, str] | None = None,
    ) -> list[dict[str, Any]]:
        if not skip_extract:
            if os.path.exists(out_dir):
                for fn in os.listdir(out_dir):
                    if fn.endswith(".png"):
                        os.remove(os.path.join(out_dir, fn))
            os.makedirs(out_dir, exist_ok=True)

        seen_grid: set[int] = set()
        results: list[dict[str, Any]] = []
        for idx in sorted(set(indices)):
            pts_sec = float(frame_table[idx]["pts_sec"])
            grid_n = VideoFrameTable.map_time_to_frame_index(pts_sec, target_fps)
            if grid_n in seen_grid:
                continue
            seen_grid.add(grid_n)

            filename = f"frame_{grid_n:05d}.png"
            dst = os.path.join(out_dir, filename)
            if not skip_extract:
                if coded_pool is not None and idx in coded_pool:
                    link_or_copy_file(coded_pool[idx], dst)
                else:
                    tmp_dir = os.path.join(out_dir, f"_tmp_{idx}")
                    os.replace(VideoFrameTable.extract_frame_slice(video_path, tmp_dir, idx, idx)[0], dst)
                    os.rmdir(tmp_dir)

            results.append({
                "path": dst, "rel_path": os.path.relpath(dst, self.run_dir).replace(os.sep, "/"),
                "filename": filename, "frame_index": grid_n, "coded_index": idx,
                "pts_sec": round(pts_sec, 6), "pict_type": frame_table[idx]["pict_type"],
            })
        return results

    def _build_milestones(
        self, win_signals: list[dict[str, Any]], record_start_media: float,
        seg_n_s: int, seg_n_e: int, target_fps: float, kept_grid: list[int],
    ) -> list[dict[str, Any]]:
        milestones: list[dict[str, Any]] = []
        for sc in win_signals:
            sc_pts = float(sc["media_time"]) - record_start_media
            raw_grid_n = VideoFrameTable.map_time_to_frame_index(max(0.0, sc_pts), target_fps)
            m_grid_n = max(seg_n_s, min(seg_n_e, raw_grid_n))
            nearest_n = min(kept_grid, key=lambda idx: abs(idx - m_grid_n)) if kept_grid else m_grid_n
            milestones.append({
                "category": sc.get("category"), "active": int(sc.get("active", 0)),
                "pts_sec": round(sc_pts, 4), "nearest_frame": f"frame_{nearest_n:05d}.png",
            })
        return milestones

    def _plan_case_windows(
        self, case_id: str, probe_path: str, record_start_media: float, table: VideoFrameTable,
        target_fps: float, *, hard_max_frames_per_window: int, overlap_frames: int,
        min_update_window_sec: float, filter_micro_update_windows: bool, dedup_static_holds: bool,
    ) -> tuple[
        list[tuple[int, int]], list[tuple[float, float]], list[tuple[str, list[dict[str, Any]]]],
        list[dict[str, Any]], float | None, int,
    ]:
        with open(probe_path, "r", encoding="utf-8") as fh:
            parsed = self.parse_probe_jsonl(fh.read())

        probe_init = parsed.get("probe_init")
        probe_init_pts = float(probe_init["media_time"]) - record_start_media if (probe_init and "media_time" in probe_init) else None
        max_grid_n = VideoFrameTable.map_time_to_frame_index(max(0.0, table.pts_list[-1]), target_fps)
        window_ranges: list[tuple[int, int]] = []
        window_pts_ranges: list[tuple[float, float]] = []
        planned_segments: list[tuple[str, list[dict[str, Any]]]] = []
        items: list[dict[str, Any]] = []
        filtered_micro = 0

        for w in parsed["windows"]:
            wid = int(w["window_id"])
            win_signals = [sc for sc in parsed["signal_changes"] if int(sc.get("window_id", -1)) == wid]
            if filter_micro_update_windows and self.is_micro_update_only_window(w, win_signals, min_update_window_sec):
                filtered_micro += 1
                continue

            target_s = float(w["start_media_time"]) - record_start_media
            target_e = float(w["end_media_time"]) - record_start_media
            n_start = min(max_grid_n, VideoFrameTable.map_time_to_frame_index(max(0.0, target_s), target_fps))
            n_end = min(max_grid_n, max(n_start, int(math.ceil(max(0.0, target_e) * target_fps - 1e-6))))
            window_ranges.append((
                VideoFrameTable.lookup_coded_index_at_grid_frame(table.pts_list, n_start, target_fps),
                VideoFrameTable.lookup_coded_index_at_grid_frame(table.pts_list, n_end, target_fps),
            ))
            window_pts_ranges.append((target_s, target_e))

            segments = self.split_extreme_window(n_start, n_end, hard_max_frames_per_window, overlap_frames)
            for seg_idx, (seg_n_s, seg_n_e) in enumerate(segments, start=1):
                suffix = "" if len(segments) == 1 else f"_part{seg_idx}"
                slice_dir = os.path.join(self.run_dir, "slices", case_id, f"window_{wid}{suffix}")
                planned_frames = table.plan_window_frames(seg_n_s, seg_n_e, target_fps)
                frames_meta: list[dict[str, Any]] = []
                for entry in planned_frames:
                    frame_path = os.path.join(slice_dir, str(entry["filename"]))
                    frames_meta.append({
                        "path": frame_path,
                        "rel_path": os.path.relpath(frame_path, self.run_dir).replace(os.sep, "/"),
                        **entry,
                    })
                if dedup_static_holds:
                    frames_meta = VideoFrameTable.deduplicate_static_hold_frames(frames_meta)

                planned_segments.append((slice_dir, frames_meta))
                kept_grid = [int(e["frame_index"]) for e in frames_meta if "frame_index" in e]
                milestones = self._build_milestones(win_signals, record_start_media, seg_n_s, seg_n_e, target_fps, kept_grid)
                items.append({
                    "item_id": f"{case_id}:window_{wid}{suffix}", "case_id": case_id, "check_type": "continuity_check",
                    "window_id": wid, "segment_index": seg_idx, "segment_count": len(segments),
                    "reasons": list(w.get("reasons", [])), "max_touches": int(w.get("max_touches", 0)),
                    "max_gestures": int(w.get("max_gestures", 0)), "max_scrolls": int(w.get("max_scrolls", 0)),
                    "target_fps": target_fps, "target_pts_range": [round(target_s, 4), round(target_e, 4)],
                    "rounded_frame_range": [seg_n_s, seg_n_e], "frame_count": len(frames_meta),
                    "milestones": milestones, "frames": frames_meta,
                })
        return window_ranges, window_pts_ranges, planned_segments, items, probe_init_pts, filtered_micro

    def _slice_case(
        self, case_entry: dict[str, Any], *, hard_max_frames_per_window: int, overlap_frames: int,
        skip_extract: bool, min_update_window_sec: float, filter_micro_update_windows: bool, dedup_static_holds: bool,
    ) -> tuple[list[dict[str, Any]], int]:
        case_id = _normalize_case_id(case_entry.get("case_id"))
        video_path = os.path.join(self.run_dir, str(case_entry["video"]))
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Missing video for case {case_id}: {video_path}")

        table = VideoFrameTable.from_video(video_path)
        if not table.rows:
            return [], 0

        if case_entry.get("recording_meta"):
            meta_path = os.path.join(self.run_dir, str(case_entry["recording_meta"]))
        else:
            meta_path = os.path.join(self.run_dir, "cases", case_id, "recording_meta.json")
        rec_meta, target_fps = self.require_target_fps(meta_path, case_id)
        record_start_media = float(rec_meta["record_start_media_time"]) if "record_start_media_time" in rec_meta else None
        probe_path = os.path.join(self.run_dir, str(case_entry["probe_log"])) if case_entry.get("probe_log") else None

        window_ranges: list[tuple[int, int]] = []
        window_pts_ranges: list[tuple[float, float]] = []
        planned_segments: list[tuple[str, list[dict[str, Any]]]] = []
        case_items: list[dict[str, Any]] = []
        probe_init_pts: float | None = None
        filtered_micro = 0

        if probe_path and os.path.isfile(probe_path) and record_start_media is not None:
            window_ranges, window_pts_ranges, planned_segments, continuity_items, probe_init_pts, filtered_micro = (
                self._plan_case_windows(
                    case_id, probe_path, record_start_media, table, target_fps,
                    hard_max_frames_per_window=hard_max_frames_per_window, overlap_frames=overlap_frames,
                    min_update_window_sec=min_update_window_sec,
                    filter_micro_update_windows=filter_micro_update_windows, dedup_static_holds=dedup_static_holds,
                )
            )
            case_items.extend(continuity_items)

        settled_indices = self.pick_settled_indices(
            table.rows, window_ranges, probe_init_pts, window_pts_ranges, pts_list=table.pts_list
        )
        needed_coded = {int(e["coded_index"]) for _dir, seg in planned_segments for e in seg if "coded_index" in e}
        needed_coded.update(int(idx) for idx in settled_indices)

        pool_dir = os.path.join(self.run_dir, "slices", case_id, "_coded_pool")
        coded_pool: dict[int, str] | None = None
        try:
            if not skip_extract and needed_coded:
                coded_pool = VideoFrameTable.extract_coded_frame_set(video_path, pool_dir, needed_coded)
                for slice_dir, seg_frames in planned_segments:
                    _reset_dir(slice_dir)
                    for entry in seg_frames:
                        link_or_copy_file(coded_pool[int(entry["coded_index"])], str(entry["path"]))

            if settled_indices:
                vis_dir = os.path.join(self.run_dir, "slices", case_id, "visual")
                vis_meta = self._extract_settled_grid_frames(
                    video_path, vis_dir, table.rows, settled_indices, target_fps,
                    skip_extract=skip_extract, coded_pool=coded_pool,
                )
                case_items.append({
                    "item_id": f"{case_id}:visual_settled", "case_id": case_id, "check_type": "visual_check",
                    "target_fps": target_fps, "frame_count": len(vis_meta), "frames": vis_meta,
                })
        finally:
            if os.path.exists(pool_dir):
                shutil.rmtree(pool_dir, ignore_errors=True)
        return case_items, filtered_micro

    def rebase_audit_plan(self) -> dict[str, Any]:
        """Rewrite guest absolute paths inside `audit_plan.json` onto `self.run_dir` without ffmpeg or queueing."""
        real_run_abs = os.path.realpath(self.run_dir)
        plan_path = os.path.join(self.run_dir, "audit_plan.json")
        if not os.path.isfile(plan_path):
            raise FileNotFoundError(f"Missing audit_plan.json: {plan_path}")

        plan = load_json(plan_path)
        old_run_dir = str(plan.get("run_dir") or "")
        plan["run_dir"] = self.run_dir
        rebased_frames = 0

        def _rebase_frame_list(frames: Any) -> None:
            nonlocal rebased_frames
            if not isinstance(frames, list):
                return
            for frame in frames:
                if not isinstance(frame, dict):
                    continue
                rel_norm = _resolve_portable_frame_rel_path(frame, old_run_dir)
                new_path = os.path.abspath(os.path.join(self.run_dir, rel_norm))
                if os.path.commonpath([real_run_abs, os.path.realpath(new_path)]) != real_run_abs:
                    raise ValueError(f"Rebased frame path escapes run_dir: {rel_norm!r}")
                if not os.path.isfile(new_path):
                    raise FileNotFoundError(f"Missing rebased slice PNG: {new_path}")
                frame["rel_path"], frame["path"] = rel_norm, new_path
                rebased_frames += 1

        jobs = plan.get("jobs") or []
        for job in jobs:
            if not isinstance(job, dict):
                continue
            _rebase_frame_list(job.get("frames"))
            for item in job.get("items") or []:
                if isinstance(item, dict):
                    _rebase_frame_list(item.get("frames"))

        save_json(plan_path, plan)
        return {"audit_plan_path": plan_path, "run_dir": self.run_dir, "rebased_frames": rebased_frames, "job_count": len(jobs)}

    def prepare_audit_jobs(
        self, *, target_frames_per_job: int = 80, max_cases_per_job: int = 10, heavy_window_frames: int = 40,
        hard_max_frames_per_window: int = 120, overlap_frames: int = 2, skip_extract: bool = False,
        min_update_window_sec: float = 0.02, filter_micro_update_windows: bool = True, dedup_static_holds: bool = False,
    ) -> dict[str, Any]:
        """Read disk artifacts under `self.run_dir`, slice fixed-FPS PNGs, and write `audit_plan.json`."""
        manifest_store = RunManifestStore(self.run_dir)
        manifest = manifest_store.load(strict_unique=True) if os.path.isfile(manifest_store.path) else None
        cases = self.discover_cases(manifest)

        items: list[dict[str, Any]] = []
        filtered_micro = 0
        for case_entry in cases:
            case_items, case_filtered = self._slice_case(
                case_entry, hard_max_frames_per_window=hard_max_frames_per_window, overlap_frames=overlap_frames,
                skip_extract=skip_extract, min_update_window_sec=min_update_window_sec,
                filter_micro_update_windows=filter_micro_update_windows, dedup_static_holds=dedup_static_holds,
            )
            items.extend(case_items)
            filtered_micro += case_filtered

        jobs = self.schedule_audit_jobs(items, target_frames_per_job, max_cases_per_job, heavy_window_frames)
        md = manifest or {}
        continuity_count = sum(1 for job in jobs if job["check_type"] == "continuity_check")
        visual_count = sum(1 for job in jobs if job["check_type"] == "visual_check")

        plan = {
            "session_id": md.get("session_id", os.path.basename(os.path.dirname(self.run_dir))),
            "run_index": md.get("run_index", 1), "run_dir": self.run_dir, "platform": md.get("platform", ""),
            "case_count": len(cases), "job_count": len(jobs),
            "continuity_job_count": continuity_count, "visual_job_count": visual_count,
            "filtered_micro_update_windows": filtered_micro,
            "scheduling": {
                "target_frames_per_job": target_frames_per_job, "max_cases_per_job": max_cases_per_job,
                "heavy_window_frames": heavy_window_frames, "hard_max_frames_per_window": hard_max_frames_per_window,
                "overlap_frames": overlap_frames, "min_update_window_sec": min_update_window_sec,
                "filter_micro_update_windows": filter_micro_update_windows,
                "filtered_micro_update_windows": filtered_micro, "dedup_static_holds": dedup_static_holds,
            },
            "jobs": jobs,
        }
        plan_path = os.path.join(self.run_dir, "audit_plan.json")
        save_json(plan_path, plan)
        return {
            "audit_plan_path": plan_path, "session_id": plan["session_id"], "run_index": plan["run_index"],
            "case_count": plan["case_count"], "job_count": plan["job_count"],
            "continuity_job_count": continuity_count, "visual_job_count": visual_count,
            "filtered_micro_update_windows": filtered_micro,
        }


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

read_decoded_frame_table = VideoFrameTable.read_decoded_frame_table
map_time_to_frame_index = VideoFrameTable.map_time_to_frame_index
lookup_coded_index_at_grid_frame = VideoFrameTable.lookup_coded_index_at_grid_frame
plan_fixed_fps_window_frames = VideoFrameTable.plan_fixed_fps_window_frames
extract_frame_slice = VideoFrameTable.extract_frame_slice
extract_fixed_fps_window_slice = VideoFrameTable.extract_fixed_fps_window_slice
extract_coded_frame_set = VideoFrameTable.extract_coded_frame_set
deduplicate_static_hold_frames = VideoFrameTable.deduplicate_static_hold_frames
round_window_to_frame_indices = VideoFrameTable.round_window_to_frame_indices

parse_probe_jsonl = CaseSlicer.parse_probe_jsonl
is_micro_update_only_window = CaseSlicer.is_micro_update_only_window
split_extreme_window = CaseSlicer.split_extreme_window
schedule_audit_jobs = CaseSlicer.schedule_audit_jobs
is_failed_manifest_case = CaseSlicer.is_failed_manifest_case


def rebase_audit_plan(run_dir: str) -> dict[str, Any]:
    return CaseSlicer(os.path.expanduser(run_dir)).rebase_audit_plan()


def prepare_audit_jobs(
    run_dir: str, target_frames_per_job: int = 80, max_cases_per_job: int = 10, heavy_window_frames: int = 40,
    hard_max_frames_per_window: int = 120, overlap_frames: int = 2, skip_extract: bool = False,
    min_update_window_sec: float = 0.02, filter_micro_update_windows: bool = True, dedup_static_holds: bool = False,
) -> dict[str, Any]:
    return CaseSlicer(run_dir).prepare_audit_jobs(
        target_frames_per_job=target_frames_per_job, max_cases_per_job=max_cases_per_job,
        heavy_window_frames=heavy_window_frames, hard_max_frames_per_window=hard_max_frames_per_window,
        overlap_frames=overlap_frames, skip_extract=skip_extract, min_update_window_sec=min_update_window_sec,
        filter_micro_update_windows=filter_micro_update_windows, dedup_static_holds=dedup_static_holds,
    )
