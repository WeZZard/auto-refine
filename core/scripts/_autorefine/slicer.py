"""RunManifestStore, capture integrity checks, decoded frame table, and deterministic fixed-FPS slicing (Layer 2)."""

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
import tempfile
from typing import Any, Mapping, Sequence

from _autorefine.primitives import (
    add_command, link_or_copy_file, load_json, locked_file, normalize_case_id, save_json, slugify, utc_now_iso,
)
from _autorefine.work_queue import ensure_queued

EXIT_INPUT_UNAVAILABLE = 18
EXIT_CAPTURE_STALE = 19

ALLOWED_INPUT_PATHS = {"hardware", "xcuitest", "simulator_control", "browser", "accessibility"}
ALLOWED_INPUT_CLASSES = {
    "pointer", "mouse", "keys", "keyboard", "touches", "gestures",
    "trackpad", "device_controls", "motion", "shake", "browser",
    "typing_text", "typing", "text",
}
INPUT_CLASS_TO_PROBE_CATEGORIES: dict[str, set[str]] = {
    "pointer": {"mouse", "touch", "scroll"},
    "mouse": {"mouse", "scroll"},
    "keys": {"keyboard", "key"},
    "keyboard": {"keyboard", "key"},
    "touches": {"touch", "gesture", "scroll"},
    "gestures": {"gesture", "touch", "scroll"},
    "trackpad": {"gesture", "scroll"},
    "typing_text": {"keyboard", "key"},
}
XCUITEST_KEYBOARD_PROBE_CATEGORIES = {"keyboard", "key", "touch", "uiview_anim", "ca_anim"}
_FAILED_RESULT_STATUSES = frozenset({"error", "failed", "fail", "timeout", "unavailable"})
_TEXT_INPUT_CLASSES = frozenset({"typing_text", "typing", "text"})
_UNPROBED_INPUT_CLASSES = frozenset({"device_controls", "motion", "shake"})


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _decode_rgb_96(image_path: str) -> bytes | None:
    if not shutil.which("ffmpeg") or not os.path.isfile(image_path):
        return None
    proc = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", image_path, "-frames:v", "1",
            "-vf", "scale=96:96:flags=area", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True, check=False,
    )
    if proc.returncode != 0 or len(proc.stdout) != 96 * 96 * 3:
        return None
    return proc.stdout


def _extract_last_video_frame(video_path: str, dst_png: str) -> bool:
    """Extract the true final decoded frame of `video_path` into `dst_png`."""
    if not shutil.which("ffmpeg") or not os.path.isfile(video_path):
        return False

    def _run_ffmpeg(*args: str) -> bool:
        proc = subprocess.run(["ffmpeg", "-y", "-v", "error", *args, dst_png], capture_output=True, check=False)
        return proc.returncode == 0 and os.path.isfile(dst_png) and os.path.getsize(dst_png) > 0

    if _run_ffmpeg("-sseof", "-1.0", "-i", video_path, "-update", "1", "-q:v", "2"):
        return True

    if shutil.which("ffprobe"):
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
                "-show_entries", "stream=nb_read_frames", "-of", "default=nokey=1:noprint_wrappers=1", video_path,
            ],
            capture_output=True, text=True, check=False,
        )
        raw_cnt = (probe.stdout or "").strip()
        if probe.returncode == 0 and raw_cnt.isdigit() and int(raw_cnt) >= 1:
            last_idx = int(raw_cnt) - 1
            if _run_ffmpeg("-i", video_path, "-vf", f"select='eq(n\\,{last_idx})'", "-frames:v", "1"):
                return True

    return _run_ffmpeg("-i", video_path, "-vf", "reverse", "-frames:v", "1")


def _compute_max_tile_l1_96(rgb_a: bytes, rgb_b: bytes, tiles: int = 8) -> float:
    size = 96
    tile_px = size // tiles
    row_bytes = tile_px * 3
    tile_channels = tile_px * tile_px * 3
    max_tile = 0.0

    for ty in range(tiles):
        y_start = ty * tile_px
        for tx in range(tiles):
            x_offset = tx * tile_px
            tile_sum = 0
            for y in range(y_start, y_start + tile_px):
                start = (y * size + x_offset) * 3
                for a, b in zip(rgb_a[start : start + row_bytes], rgb_b[start : start + row_bytes]):
                    tile_sum += abs(a - b)
            max_tile = max(max_tile, tile_sum / tile_channels)
    return round(max_tile, 3)


def read_probe_events(
    path: str, app_bundle_id: str | None, *, process: str | None = None,
) -> list[dict[str, Any]]:
    """Read one app launch. Probe windows have process-local IDs, so never combine logs."""
    if not isinstance(app_bundle_id, str) or not app_bundle_id.strip():
        raise ValueError("Missing expected app bundle ID. Supply --app-bundle-id from the selected build.")
    events: list[dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, 1):
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError(f"Invalid probe event at {path}:{line_no}.")
            kind = event.get("type")
            if kind == "probe_init":
                actual = event.get("bundle_id")
                name = event.get("process")
                if actual != app_bundle_id:
                    raise ValueError(f"Expected app {app_bundle_id!r}, got probe_init for {actual!r} ({name!r}).")
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("Missing process name in probe_init. Rebuild the continuity probe for the app's platform.")
                if process is not None and name != process:
                    raise ValueError(f"Expected process {process!r}, got {name!r} in probe_init.")
                if events:
                    raise ValueError("Multiple probe_init events. Record each app launch in a separate case.")
            elif not events:
                raise ValueError("The probe log must begin with probe_init.")
            elif any(key in event and event[key] != events[0][key] for key in ("bundle_id", "process")):
                raise ValueError(f"Conflicting probe identity at {path}:{line_no}.")
            if kind in ("probe_init", "window_start", "window_end", "signal_change"):
                events.append(event)
    if not events:
        raise ValueError(f"Missing probe_init in {path}.")
    return events


def _recording_meta_path(run_dir: str, case: dict[str, Any]) -> str:
    relative = case.get("recording_meta") or os.path.join("cases", normalize_case_id(case["case_id"]), "recording_meta.json")
    return os.path.join(run_dir, relative)


def _recorded_probe_events(
    run_dir: str, case: dict[str, Any], meta: dict[str, Any], *,
    path: str | None = None, app_bundle_id: str | None = None,
) -> list[dict[str, Any]]:
    """Input checks and slicing must agree on whether the recording has a verified probe."""
    if not case.get("probe_log"):
        if meta.get("probe_enabled") or meta.get("probe_process"):
            raise ValueError(f"Missing probe log for case {case['case_id']}.")
        if path is not None or app_bundle_id is not None:
            raise ValueError("This case was recorded without a probe.")
        return []
    if meta.get("probe_enabled") is False or not meta.get("probe_process"):
        raise ValueError(f"Missing or inconsistent probe identity for case {case['case_id']}. Recapture the case.")
    recorded_path = os.path.join(run_dir, case["probe_log"])
    if path is not None and os.path.realpath(path) != os.path.realpath(recorded_path):
        raise ValueError("The supplied probe log does not belong to the recorded case.")
    if app_bundle_id is not None and app_bundle_id != meta.get("app_bundle_id"):
        raise ValueError("--app-bundle-id conflicts with the recorded case.")
    return read_probe_events(recorded_path, meta.get("app_bundle_id"), process=meta["probe_process"])


def _parse_probe_intervals(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    intervals: list[dict[str, Any]] = []
    open_windows: dict[Any, dict[str, Any]] = {}
    for ev in events:
        etype, wid = ev.get("type"), ev.get("window_id")
        if etype == "window_start":
            open_windows[wid] = {
                "start": float(ev.get("media_time") or 0.0),
                "categories": {str(ev.get("reason") or "")},
            }
        elif etype == "signal_change" and wid in open_windows and ev.get("category"):
            open_windows[wid]["categories"].add(str(ev["category"]))
        elif etype == "window_end":
            active = open_windows.pop(wid, None)
            start_t = float(ev.get("start_media_time") or (active["start"] if active else 0.0))
            end_t = float(ev.get("close_media_time") or ev.get("end_media_time") or start_t)
            categories = set(active["categories"]) if active else set()
            categories.update(str(r) for r in (ev.get("reasons") or []))
            intervals.append({"start": start_t, "end": end_t, "categories": categories})

    for active in open_windows.values():
        intervals.append({"start": active["start"], "end": active["start"] + 5.0, "categories": active["categories"]})
    return intervals


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class RunManifestStore:
    """Single authoritative locked store for `<run_dir>/run_manifest.json`."""

    def __init__(self, run_dir: str) -> None:
        self.run_dir = os.path.abspath(run_dir)
        self.path = os.path.join(self.run_dir, "run_manifest.json")

    @classmethod
    def _validate_unique_cases(cls, manifest: dict[str, Any], path: str) -> None:
        seen: set[str] = set()
        for entry in manifest.get("cases") or []:
            if not isinstance(entry, dict):
                continue
            cid = normalize_case_id(entry.get("case_id"))
            if not cid:
                continue
            if cid in seen:
                raise ValueError(f"Duplicate canonical case_id '{cid}' in {path}")
            seen.add(cid)

    def load(self, *, strict_unique: bool = True) -> dict[str, Any]:
        """Load `run_manifest.json`, rejecting duplicate canonical case IDs when `strict_unique=True`."""
        manifest = load_json(self.path)
        if strict_unique:
            self._validate_unique_cases(manifest, self.path)
        return manifest

    def _load_or_init_locked(self, *, platform: str = "", udid: str = "") -> dict[str, Any]:
        if os.path.isfile(self.path):
            return load_json(self.path)
        run_name = os.path.basename(self.run_dir)
        run_index = int(run_name.split("-", 1)[1]) if run_name.startswith("run-") and run_name.split("-", 1)[1].isdigit() else 1
        manifest: dict[str, Any] = {
            "session_id": os.path.basename(os.path.dirname(self.run_dir)),
            "session_dir": os.path.dirname(self.run_dir),
            "run_index": run_index,
            "run_dir": self.run_dir,
            "platform": platform,
            "device": udid,
            "udid": udid,
            "created_at_utc": utc_now_iso(),
            "cases": [],
        }
        save_json(self.path, manifest)
        return manifest

    def record_case(self, case_entry: dict[str, Any], *, platform: str = "", udid: str = "") -> dict[str, Any]:
        """Atomically replace all entries sharing the canonical `case_id` and reset prior verification."""
        canonical_cid = normalize_case_id(case_entry.get("case_id"))
        if not canonical_cid:
            raise ValueError("Cannot record manifest case with empty case_id.")

        with locked_file(self.path):
            manifest = self._load_or_init_locked(platform=platform, udid=udid)
            existing_cases = manifest.get("cases") or []
            kept: list[dict[str, Any]] = []
            max_gen = 0
            for entry in existing_cases:
                if not isinstance(entry, dict):
                    continue
                entry_cid = normalize_case_id(entry.get("case_id"))
                entry_raw_cid = normalize_case_id(entry.get("raw_case_id"))
                if canonical_cid in (entry_cid, entry_raw_cid):
                    raw_gen = entry.get("capture_generation")
                    if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen > max_gen:
                        max_gen = raw_gen
                    continue
                kept.append(entry)

            normalized_entry = dict(case_entry)
            normalized_entry["case_id"] = canonical_cid
            normalized_entry["capture_generation"] = max_gen + 1
            for stale_key in ("integrity_verified", "inputs_check_passed", "stale_check_passed", "status", "failure_reason"):
                normalized_entry.pop(stale_key, None)

            manifest["cases"] = [*kept, normalized_entry]
            save_json(self.path, manifest)
            return normalized_entry

    def _match_case_entries(self, manifest: dict[str, Any], case_id: Any) -> list[dict[str, Any]]:
        target_cid = normalize_case_id(case_id)
        if not target_cid:
            return []
        target_slug = slugify(target_cid, "")
        exact: list[dict[str, Any]] = []
        slug_matches: list[dict[str, Any]] = []
        for entry in manifest.get("cases") or []:
            if not isinstance(entry, dict):
                continue
            entry_cid = normalize_case_id(entry.get("case_id"))
            entry_raw_cid = normalize_case_id(entry.get("raw_case_id"))
            if target_cid in (entry_cid, entry_raw_cid):
                exact.append(entry)
            elif target_slug and target_slug in (slugify(entry_cid, ""), slugify(entry_raw_cid, "")):
                slug_matches.append(entry)
        if exact:
            return exact
        return slug_matches

    def resolve_case(self, manifest: dict[str, Any], case_id: Any) -> dict[str, Any] | None:
        """Resolve one case in a loaded manifest, preferring exact identifiers over slugs."""
        matches = self._match_case_entries(manifest, case_id)
        if len(matches) > 1:
            raise ValueError(f"Ambiguous case_id '{case_id}' matched multiple entries in {self.path}")
        return matches[0] if matches else None

    def get_case_state(self, case_id: Any) -> tuple[bool, int | None]:
        """Return `(found, capture_generation)` for `case_id` in `run_manifest.json`."""
        if not os.path.isfile(self.path):
            return (False, None)
        entry = self.resolve_case(self.load(), case_id)
        return self.case_state_from(entry)

    @staticmethod
    def case_state_from(entry: dict[str, Any] | None) -> tuple[bool, int | None]:
        """Read the generation directly from the selected recording."""
        if entry is None:
            return (False, None)
        raw_gen = entry.get("capture_generation")
        gen = raw_gen if (isinstance(raw_gen, int) and not isinstance(raw_gen, bool)) else None
        return (True, gen)

    def invalidate_case_for_rerecording(self, case_id: Any) -> bool:
        """Advance `capture_generation` and reset verification flags before re-recording an existing case."""
        target_cid = normalize_case_id(case_id)
        if not target_cid or not os.path.isfile(self.path):
            return False
        with locked_file(self.path):
            manifest = self.load(strict_unique=True)
            matches = self._match_case_entries(manifest, target_cid)
            if not matches:
                return False
            for entry in matches:
                raw_gen = entry.get("capture_generation")
                cur_gen = raw_gen if (isinstance(raw_gen, int) and not isinstance(raw_gen, bool) and raw_gen >= 0) else 0
                entry["capture_generation"] = cur_gen + 1
                entry["integrity_verified"] = False
                entry["inputs_check_passed"] = False
                entry["stale_check_passed"] = False
                entry.pop("status", None)
                entry.pop("failure_reason", None)
            save_json(self.path, manifest)
            return True

    def record_integrity_check(
        self, case_id: Any, *, failed_reason: str | None = None, check_key: str | None = None
    ) -> bool:
        """Update integrity verification status under lock on the matching case entry."""
        target_cid = normalize_case_id(case_id)
        if not target_cid or not os.path.isfile(self.path):
            return False

        with locked_file(self.path):
            manifest = self.load()
            entry = self.resolve_case(manifest, target_cid)
            if entry is None:
                return False

            if failed_reason:
                entry.update(status="failed", failure_reason=failed_reason, integrity_verified=False)
            elif check_key:
                entry[check_key] = True
                already_failed = (
                    str(entry.get("status") or "").strip().lower() == "failed"
                    or bool(entry.get("failure_reason"))
                )
                if already_failed:
                    entry["integrity_verified"] = False
                else:
                    resolved_cid = normalize_case_id(entry.get("case_id")) or target_cid
                    settle_png = os.path.join(self.run_dir, "cases", resolved_cid, "settle_check.png")
                    stale_required = bool(entry.get("stale_check_required")) or os.path.isfile(settle_png)
                    entry["integrity_verified"] = bool(
                        entry.get("inputs_check_passed") and (not stale_required or entry.get("stale_check_passed"))
                    )
            else:
                return False

            save_json(self.path, manifest)
            return True


class CaptureIntegrityVerifier:
    """Verifies capture freshness, input-event delivery, and manifest integrity flags."""

    def __init__(self, run_dir: str | None = None, case_id: Any = None, *, update_manifest: bool = True) -> None:
        self.run_dir = os.path.abspath(run_dir) if run_dir else None
        self.case_id = normalize_case_id(case_id) or None
        self.update_manifest = update_manifest

    @classmethod
    def is_failed_result(cls, result: Any) -> bool:
        """Return True when an input-driver event result represents missing or failed delivery."""
        if result is None:
            return True
        if isinstance(result, bool):
            return not result
        if isinstance(result, str):
            low = result.strip().lower()
            return not low or low in _FAILED_RESULT_STATUSES or low.startswith("error:")
        if isinstance(result, dict):
            if result.get("error") or result.get("ok") is False or result.get("success") is False:
                return True
            status = result.get("status")
            if status is not None and str(status).strip().lower() in _FAILED_RESULT_STATUSES:
                return True
            return False
        return False

    def update_manifest_case(
        self, *, failed_reason: str | None = None, check_key: str | None = None
    ) -> bool:
        """Record pass/fail integrity state on the matching case entry in `run_manifest.json`."""
        if not self.update_manifest or not self.run_dir or not self.case_id:
            return True
        store = RunManifestStore(self.run_dir)
        if not os.path.isfile(store.path):
            return True
        return store.record_integrity_check(
            self.case_id, failed_reason=failed_reason, check_key=check_key,
        )

    def _stale_failure(
        self, detail: str, *, max_mean_l1: float, max_block_l1: float,
        mean_l1: float | None = None, max_tile_l1: float | None = None,
    ) -> dict[str, Any]:
        self.update_manifest_case(failed_reason="capture_stale")
        result: dict[str, Any] = {
            "ok": False, "mean_l1": mean_l1, "max_tile_l1": max_tile_l1,
            "failure_reason": "capture_stale", "detail": detail,
        }
        if mean_l1 is not None:
            result.update(max_mean_l1=max_mean_l1, max_block_l1=max_block_l1)
        return result

    def check_stale_frame(
        self, video_path: str, reference_image_path: str, *, max_mean_l1: float = 12.0, max_block_l1: float = 28.0
    ) -> dict[str, Any]:
        """Compare the true final frame of `video_path` against `reference_image_path`."""
        with tempfile.TemporaryDirectory() as tmp:
            last_png = os.path.join(tmp, "last_video_frame.png")
            if not _extract_last_video_frame(video_path, last_png):
                return self._stale_failure(
                    f"Could not decode final frame from {video_path}.",
                    max_mean_l1=max_mean_l1, max_block_l1=max_block_l1,
                )

            rgb_vid, rgb_ref = _decode_rgb_96(last_png), _decode_rgb_96(reference_image_path)
            if rgb_vid is None or rgb_ref is None:
                return self._stale_failure(
                    "Could not decode video last frame or settle screenshot for comparison.",
                    max_mean_l1=max_mean_l1, max_block_l1=max_block_l1,
                )

            mean_l1 = round(sum(abs(a - b) for a, b in zip(rgb_vid, rgb_ref)) / len(rgb_vid), 3)
            max_tile_l1 = _compute_max_tile_l1_96(rgb_vid, rgb_ref, tiles=8)
            if mean_l1 > max_mean_l1 or max_tile_l1 > max_block_l1:
                return self._stale_failure(
                    f"Final video frame differs from independent settle capture "
                    f"(mean L1 {mean_l1} vs {max_mean_l1}, max tile L1 {max_tile_l1} vs {max_block_l1}).",
                    max_mean_l1=max_mean_l1, max_block_l1=max_block_l1,
                    mean_l1=mean_l1, max_tile_l1=max_tile_l1,
                )

            self.update_manifest_case(check_key="stale_check_passed")
            return {
                "ok": True, "mean_l1": mean_l1, "max_mean_l1": max_mean_l1,
                "max_tile_l1": max_tile_l1, "max_block_l1": max_block_l1, "failure_reason": None,
            }

    @classmethod
    def _parse_input_events(cls, input_events_path: str) -> tuple[int, list[dict[str, Any]], list[str]]:
        setup_count = 0
        prev_t: float | None = None
        test_events: list[dict[str, Any]] = []
        violations: list[str] = []

        with open(input_events_path, "r", encoding="utf-8") as fh:
            for line_no, raw in enumerate(fh, start=1):
                stripped = raw.strip()
                if not stripped:
                    continue
                try:
                    ev = json.loads(stripped)
                except ValueError as exc:
                    violations.append(f"Line {line_no}: invalid JSON ({exc})")
                    continue
                if not isinstance(ev, dict):
                    violations.append(f"Line {line_no}: expected JSON object.")
                    continue

                phase = str(ev.get("phase") or "test").strip().lower()
                if phase not in ("setup", "test"):
                    violations.append(f"Line {line_no}: invalid phase '{phase}' (expected 'setup' or 'test').")
                    continue
                if cls.is_failed_result(ev.get("result")):
                    violations.append(f"Line {line_no}: driver reported missing or failed result ({ev.get('result')!r}).")
                if phase == "setup":
                    setup_count += 1
                    continue

                test_events.append(ev)
                raw_t = ev.get("t")
                if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)) or not math.isfinite(float(raw_t)):
                    violations.append(f"Line {line_no}: test input missing finite numeric timestamp 't'.")
                else:
                    t_val = float(raw_t)
                    if prev_t is not None and t_val + 1e-6 < prev_t:
                        violations.append(f"Line {line_no}: non-monotonic timestamp t={t_val} < previous {prev_t}.")
                    prev_t = t_val

                inp_class = str(ev.get("class") or "").strip().lower()
                inp_path = str(ev.get("path") or "").strip().lower()
                if inp_class not in ALLOWED_INPUT_CLASSES:
                    violations.append(f"Line {line_no}: unknown or empty input class '{inp_class}'.")
                if inp_path not in ALLOWED_INPUT_PATHS:
                    violations.append(f"Line {line_no}: unknown or forbidden input path '{inp_path}'.")
                elif inp_path == "accessibility" and inp_class not in _TEXT_INPUT_CLASSES:
                    violations.append(
                        f"Line {line_no}: forbidden accessibility input path for test class "
                        f"'{inp_class}' (target: {ev.get('target')!r})."
                    )

        return setup_count, test_events, violations

    def _case_probe_events(self, path: str | None, app_bundle_id: str | None) -> list[dict[str, Any]]:
        """Use the recorded app and log for a case even if the caller omits --probe-jsonl."""
        if self.run_dir and self.case_id:
            store = RunManifestStore(self.run_dir)
            case = store.resolve_case(store.load(), self.case_id) if os.path.isfile(store.path) else None
            if case:
                meta_path = _recording_meta_path(self.run_dir, case)
                if case.get("probe_log") or case.get("recording_meta") or os.path.isfile(meta_path):
                    return _recorded_probe_events(
                        self.run_dir, case, load_json(meta_path), path=path, app_bundle_id=app_bundle_id,
                    )
        if path is not None:
            return read_probe_events(path, app_bundle_id)
        if app_bundle_id is not None:
            raise ValueError("An app bundle ID requires a probe log.")
        return []

    @classmethod
    def _check_probe_alignment(
        cls, test_events: list[dict[str, Any]], probe_events: list[dict[str, Any]], tolerance_sec: float
    ) -> list[str]:
        intervals = _parse_probe_intervals(probe_events)
        violations: list[str] = []

        for idx, ev in enumerate(test_events, start=1):
            inp_class = str(ev.get("class") or "").strip().lower()
            inp_path = str(ev.get("path") or "").strip().lower()
            raw_t = ev.get("t")
            if inp_path in ("accessibility", "browser") or inp_class in _UNPROBED_INPUT_CLASSES:
                continue
            if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)):
                continue

            t_ev = float(raw_t)
            if inp_path == "xcuitest" and inp_class in ("keys", "keyboard"):
                allowed_cats = XCUITEST_KEYBOARD_PROBE_CATEGORIES
            else:
                allowed_cats = INPUT_CLASS_TO_PROBE_CATEGORIES.get(inp_class)

            matched = any(
                (iv["start"] - tolerance_sec) <= t_ev <= (iv["end"] + tolerance_sec)
                and (not allowed_cats or bool(iv["categories"] & allowed_cats))
                for iv in intervals
            )
            if not matched:
                violations.append(f"Test input #{idx} (class='{inp_class}', t={t_ev:.3f}) has no matching probe interval.")
        return violations

    def _input_check_result(
        self, ok: bool, setup_events: int, test_events_count: int, violations: list[str], *,
        failure_reason: str = "hardware_input_unavailable",
    ) -> dict[str, Any]:
        self.update_manifest_case(
            check_key="inputs_check_passed" if ok else None,
            failed_reason=None if ok else failure_reason,
        )
        return {
            "ok": ok, "setup_events": setup_events, "test_events": test_events_count,
            "failure_reason": None if ok else failure_reason, "violations": violations,
        }

    def check_input_events(
        self, input_events_path: str, *, probe_jsonl_path: str | None = None,
        tolerance_sec: float = 1.0, allow_static: bool = False, app_bundle_id: str | None = None,
    ) -> dict[str, Any]:
        """Fail-closed validation of `input_events.jsonl` against the Input Event Contract."""
        try:
            probe_events = self._case_probe_events(probe_jsonl_path, app_bundle_id)
        except (OSError, ValueError) as exc:
            return self._input_check_result(
                False, 0, 0, [f"Cannot verify probe log: {exc}"], failure_reason="probe_identity_unverified",
            )

        if not os.path.isfile(input_events_path):
            if allow_static:
                return self._input_check_result(True, 0, 0, [])
            return self._input_check_result(False, 0, 0, [f"Missing input_events.jsonl at '{input_events_path}'."])

        setup_count, test_events, violations = self._parse_input_events(input_events_path)
        if not allow_static and not test_events:
            violations.append("Zero phase='test' input events recorded in input_events.jsonl.")
        if probe_events:
            violations.extend(self._check_probe_alignment(test_events, probe_events, tolerance_sec))

        return self._input_check_result(not violations, setup_count, len(test_events), violations)


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------


def check_stale_frame(
    video_path: str, reference_image_path: str, max_mean_l1: float = 12.0, max_block_l1: float = 28.0,
    run_dir: str | None = None, case_id: str | None = None, update_manifest: bool = True,
) -> dict[str, Any]:
    verifier = CaptureIntegrityVerifier(run_dir=run_dir, case_id=case_id, update_manifest=update_manifest)
    return verifier.check_stale_frame(video_path, reference_image_path, max_mean_l1=max_mean_l1, max_block_l1=max_block_l1)


def check_input_events(
    input_events_path: str, probe_jsonl_path: str | None = None, tolerance_sec: float = 1.0,
    run_dir: str | None = None, case_id: str | None = None, allow_static: bool = False, update_manifest: bool = True,
    app_bundle_id: str | None = None,
) -> dict[str, Any]:
    verifier = CaptureIntegrityVerifier(run_dir=run_dir, case_id=case_id, update_manifest=update_manifest)
    return verifier.check_input_events(
        input_events_path, probe_jsonl_path=probe_jsonl_path, tolerance_sec=tolerance_sec, allow_static=allow_static,
        app_bundle_id=app_bundle_id,
    )

# ---------------------------------------------------------------------------
# Frame slicing & audit job packing
# ---------------------------------------------------------------------------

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


class VideoFrameTable:
    """Decoded video frame metadata, fixed-FPS grid lookup, window planning, and ffmpeg slicing."""

    def __init__(self, rows: Sequence[Mapping[str, Any]], *, video_path: str | None = None) -> None:
        self._rows: list[dict[str, Any]] = [
            {"index": int(row["index"]), "pts_sec": float(row["pts_sec"]), "pict_type": str(row.get("pict_type", "?"))}
            for row in rows
        ]
        self._pts_list: list[float] = [float(row["pts_sec"]) for row in self._rows]
        self._video_path = video_path

    @property
    def rows(self) -> list[dict[str, Any]]:
        return self._rows

    @property
    def pts_list(self) -> list[float]:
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

    def _plan_settled_frames(
        self, out_dir: str, frame_table: list[dict[str, Any]], indices: list[int], target_fps: float,
    ) -> list[dict[str, Any]]:
        """Keep the first decoded frame in each grid slot and record its final path."""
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
        self, case_id: str, events: list[dict[str, Any]], record_start_media: float, table: VideoFrameTable,
        target_fps: float, *, hard_max_frames_per_window: int, overlap_frames: int,
        min_update_window_sec: float, filter_micro_update_windows: bool, dedup_static_holds: bool,
    ) -> tuple[
        list[tuple[int, int]], list[tuple[float, float]], list[tuple[str, list[dict[str, Any]]]],
        list[dict[str, Any]], float | None, int,
    ]:
        probe_init = events[0]
        probe_init_pts = float(probe_init["media_time"]) - record_start_media if "media_time" in probe_init else None
        max_grid_n = VideoFrameTable.map_time_to_frame_index(max(0.0, table.pts_list[-1]), target_fps)
        window_ranges: list[tuple[int, int]] = []
        window_pts_ranges: list[tuple[float, float]] = []
        planned_segments: list[tuple[str, list[dict[str, Any]]]] = []
        items: list[dict[str, Any]] = []
        filtered_micro = 0

        signals_by_window: dict[int, list[dict[str, Any]]] = {}
        windows = (event for event in events if event["type"] == "window_end")
        for index, w in enumerate(windows):
            wid = int(w["window_id"])
            # As before, validate the first window before reading any signal IDs.
            if index == 0:
                for signal in events:
                    if signal["type"] != "signal_change":
                        continue
                    signal_id = int(signal.get("window_id", -1))
                    signals_by_window.setdefault(signal_id, []).append(signal)
            win_signals = signals_by_window.get(wid, [])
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
        stage_root: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        case_id = _normalize_case_id(case_entry.get("case_id"))
        video_path = os.path.join(self.run_dir, str(case_entry["video"]))
        if not os.path.isfile(video_path):
            raise FileNotFoundError(f"Missing video for case {case_id}: {video_path}")

        case_slices_root = os.path.join(self.run_dir, "slices", case_id)
        table = VideoFrameTable.from_video(video_path)
        if not table.rows:
            if stage_root is None and not skip_extract and os.path.isdir(case_slices_root):
                shutil.rmtree(case_slices_root, ignore_errors=True)
            return [], 0

        meta_path = _recording_meta_path(self.run_dir, case_entry)
        rec_meta, target_fps = self.require_target_fps(meta_path, case_id)
        record_start_media = float(rec_meta["record_start_media_time"]) if "record_start_media_time" in rec_meta else None
        events = _recorded_probe_events(self.run_dir, case_entry, rec_meta)

        window_ranges: list[tuple[int, int]] = []
        window_pts_ranges: list[tuple[float, float]] = []
        planned_segments: list[tuple[str, list[dict[str, Any]]]] = []
        case_items: list[dict[str, Any]] = []
        probe_init_pts: float | None = None
        filtered_micro = 0

        if events:
            if record_start_media is None:
                raise ValueError(f"Missing recording start time for case {case_id}.")
            window_ranges, window_pts_ranges, planned_segments, continuity_items, probe_init_pts, filtered_micro = (
                self._plan_case_windows(
                    case_id, events, record_start_media, table, target_fps,
                    hard_max_frames_per_window=hard_max_frames_per_window, overlap_frames=overlap_frames,
                    min_update_window_sec=min_update_window_sec,
                    filter_micro_update_windows=filter_micro_update_windows, dedup_static_holds=dedup_static_holds,
                )
            )
            case_items.extend(continuity_items)

        settled_indices = self.pick_settled_indices(
            table.rows, window_ranges, probe_init_pts, window_pts_ranges, pts_list=table.pts_list
        )
        # Keep the decoder selection unchanged even when timestamps share a visual slot.
        needed_coded = {int(f["coded_index"]) for _, frames in planned_segments for f in frames if "coded_index" in f}
        needed_coded.update(settled_indices)

        if settled_indices:
            vis_dir = os.path.join(case_slices_root, "visual")
            vis_meta = self._plan_settled_frames(vis_dir, table.rows, settled_indices, target_fps)
            planned_segments.append((vis_dir, vis_meta))
            case_items.append({
                "item_id": f"{case_id}:visual_settled", "case_id": case_id, "check_type": "visual_check",
                "target_fps": target_fps, "frame_count": len(vis_meta), "frames": vis_meta,
            })
        if skip_extract:
            return case_items, filtered_micro

        # Decode once and materialize both kinds of segment away from the published slices.
        slices_parent = os.path.join(self.run_dir, "slices")
        os.makedirs(slices_parent, exist_ok=True)
        stage_dir = tempfile.mkdtemp(prefix=f".stage_{case_id}_", dir=slices_parent)
        pool_dir = os.path.join(stage_dir, "_coded_pool")
        try:
            if needed_coded:
                coded_pool = VideoFrameTable.extract_coded_frame_set(video_path, pool_dir, needed_coded)
                for final_dir, frames in planned_segments:
                    staged_dir = os.path.join(stage_dir, os.path.basename(final_dir))
                    _reset_dir(staged_dir)
                    for frame in frames:
                        dst = os.path.join(staged_dir, str(frame["filename"]))
                        link_or_copy_file(coded_pool[int(frame["coded_index"])], dst)

            if os.path.exists(pool_dir):
                shutil.rmtree(pool_dir, ignore_errors=True)
            if os.path.exists(case_slices_root):
                shutil.rmtree(case_slices_root)
            os.replace(stage_dir, case_slices_root)
        finally:
            if os.path.exists(stage_dir):
                shutil.rmtree(stage_dir, ignore_errors=True)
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

extract_coded_frame_set = VideoFrameTable.extract_coded_frame_set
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

# ---------------------------------------------------------------------------
# CLI subcommand handlers (`autorefine.py capture slice|check-inputs|check-stale`)
# ---------------------------------------------------------------------------


def slice_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autorefine.py capture slice",
        description=(
            "Align video with probe events and write PNG slices and audit_plan.json.\n"
            "Each case needs a positive target_fps in recording_meta.json. Decoding\n"
            "uses ffmpeg and ffprobe and enters the local test queue automatically.\n"
            "Print JSON with the plan path and job counts. Invalid input exits 2."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Example:\n  python3 %(prog)s --run-dir "$run_dir"',
    )
    parser.add_argument("--run-dir", required=True, help="Read the run-N directory containing run_manifest.json and cases/.")
    parser.add_argument(
        "--rebase-only",
        action="store_true",
        default=False,
        help="Rewrite guest absolute paths in an existing audit_plan.json onto --run-dir without ffmpeg or queueing.",
    )
    parser.add_argument("--target-frames-per-job", type=int, default=80,
                        help="Aim for this many frames per shared audit job (default: %(default)s).")
    parser.add_argument("--max-cases-per-job", type=int, default=10,
                        help="Limit distinct cases in a shared job (default: %(default)s).")
    parser.add_argument("--heavy-window-frames", type=int, default=40,
                        help="Give windows with at least this many frames a dedicated job (default: %(default)s).")
    parser.add_argument("--hard-max-frames-per-window", type=int, default=120,
                        help="Split longer continuity windows into overlapping segments (default: %(default)s frames).")
    parser.add_argument("--overlap-frames", type=int, default=2,
                        help="Share this many frames between segments. Keep below the split limit (default: %(default)s).")
    parser.add_argument("--min-update-window-sec", type=float, default=0.02,
                        help="Filter shorter single-tick update windows without explicit signals (default: %(default)s seconds).")
    parser.add_argument("--no-filter-micro-update-windows", dest="filter_micro_update_windows", action="store_false",
                        default=True, help="Retain even the shortest update-only windows.")
    parser.add_argument("--dedup-static-holds", action="store_true", default=False,
                        help="Keep just the first and last frames of holds spanning at least three identical coded frames.")
    args = parser.parse_args(argv)
    if args.rebase_only:
        try:
            summary = rebase_audit_plan(args.run_dir)
        except (OSError, ValueError) as exc:
            print(f"[prepare_audit_jobs] rebase error: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(summary, indent=2))
        return 0

    cli_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "autorefine.py"))
    raw_sub_argv = list(sys.argv[1:] if argv is None else argv)
    ensure_queued(
        label=f"prepare_audit_jobs {os.path.basename(os.path.normpath(args.run_dir))}",
        argv=["capture", "slice", *raw_sub_argv],
        script_path=cli_path,
    )

    try:
        summary = prepare_audit_jobs(
            run_dir=args.run_dir,
            target_frames_per_job=args.target_frames_per_job,
            max_cases_per_job=args.max_cases_per_job,
            heavy_window_frames=args.heavy_window_frames,
            hard_max_frames_per_window=args.hard_max_frames_per_window,
            overlap_frames=args.overlap_frames,
            min_update_window_sec=args.min_update_window_sec,
            filter_micro_update_windows=args.filter_micro_update_windows,
            dedup_static_holds=args.dedup_static_holds,
        )
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0


def cmd_check_stale(args: argparse.Namespace) -> int:
    res = check_stale_frame(
        video_path=args.video,
        reference_image_path=args.reference_image,
        max_mean_l1=args.max_mean_l1,
        max_block_l1=args.max_block_l1,
        run_dir=args.run_dir,
        case_id=args.case_id,
        update_manifest=not args.no_update_manifest,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else EXIT_CAPTURE_STALE


def cmd_check_inputs(args: argparse.Namespace) -> int:
    res = check_input_events(
        input_events_path=args.input_events,
        probe_jsonl_path=args.probe_jsonl,
        app_bundle_id=args.app_bundle_id,
        tolerance_sec=args.tolerance_sec,
        run_dir=args.run_dir,
        case_id=args.case_id,
        allow_static=args.allow_static,
        update_manifest=not args.no_update_manifest,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else EXIT_INPUT_UNAVAILABLE


def build_integrity_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autorefine.py capture", description="Verify capture frame freshness and input-event delivery.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_manifest_options(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run-dir", default=None, help="Use with --case-id to update integrity in run-N/run_manifest.json.")
        p.add_argument("--case-id", default=None, help="Select the recorded case to update in the run manifest.")
        p.add_argument("--no-update-manifest", action="store_true", help="Read evidence without changing the run manifest.")

    p_st = add_command(
        sub, "check-stale", "Compare the last video frame with an independent settled screenshot.",
        "Print JSON with the result and differences. Exit 19 means capture_stale. Recapture the case "
        "if decoding fails or either difference exceeds its limit.",
        example='--video "$case_dir/video.mp4" --reference-image "$case_dir/settle_check.png" '
                '--run-dir "$run_dir" --case-id "$case_id"',
    )
    p_st.add_argument("--video", required=True, help="Read the recorded video for this case.")
    p_st.add_argument("--reference-image", required=True, help="Read a screenshot of the same view taken at final settle.")
    p_st.add_argument("--max-mean-l1", type=float, default=12.0,
                      help="Limit the mean absolute difference over the image (default: %(default)s).")
    p_st.add_argument("--max-block-l1", type=float, default=28.0,
                      help="Limit the largest tile's mean absolute difference (default: %(default)s).")
    add_manifest_options(p_st)
    p_st.set_defaults(func=cmd_check_stale)

    p_in = add_command(
        sub, "check-inputs", "Verify recorded input events and optional probe timing.",
        "Print JSON with counts and violations. Exit 18 means hardware_input_unavailable or probe_identity_unverified. "
        "Setup events do not count as test input. All driver results must indicate success. "
        f"Use a class from {', '.join(sorted(ALLOWED_INPUT_CLASSES))}. "
        f"Choose a path from {', '.join(sorted(ALLOWED_INPUT_PATHS))}. "
        f"Only {', '.join(sorted(_TEXT_INPUT_CLASSES))} may use accessibility.",
        example='--input-events "$case_dir/input_events.jsonl" '
                '--run-dir "$run_dir" --case-id "$case_id"',
    )
    p_in.add_argument("--input-events", required=True,
                      help="Read one JSON object per line with monotonic t in seconds, phase (setup or test, default test), "
                           "class, path, target and the driver's result.")
    p_in.add_argument("--probe-jsonl", help="Use this log for a standalone check. A recorded case uses its own probe log.")
    p_in.add_argument("--app-bundle-id", help="Expected app bundle ID for a standalone probe log. Recorded cases supply it automatically.")
    p_in.add_argument("--tolerance-sec", type=float, default=1.0,
                      help="Allow this many seconds on either side of a probe interval (default: %(default)s).")
    add_manifest_options(p_in)
    p_in.add_argument("--allow-static", action="store_true",
                      help="Allow an absent input log or no test events for a static inspection.")
    p_in.set_defaults(func=cmd_check_inputs)

    return parser


def integrity_cli_main(argv: list[str] | None = None) -> int:
    parser = build_integrity_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
