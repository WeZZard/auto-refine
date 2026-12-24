"""Capture freshness (`check_stale_frame`) and input-event delivery (`check_input_events`) verification (Layer 1)."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import tempfile
from typing import Any

from _autorefine.common import load_json, locked_file, normalize_case_id, save_json, utc_now_iso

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


def _parse_probe_intervals(probe_jsonl_path: str) -> list[dict[str, Any]]:
    intervals: list[dict[str, Any]] = []
    open_windows: dict[Any, dict[str, Any]] = {}

    with open(probe_jsonl_path, "r", encoding="utf-8") as fh:
        for raw in fh:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                ev = json.loads(stripped)
            except ValueError:
                continue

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

    def record_integrity_check(
        self, case_id: Any, *, failed_reason: str | None = None, check_key: str | None = None,
        expected_generation: int | None = None,
    ) -> bool:
        """Update integrity verification status under lock without letting a pass overwrite a failure."""
        target_cid = normalize_case_id(case_id)
        if not target_cid or not os.path.isfile(self.path):
            return False

        with locked_file(self.path):
            try:
                manifest = load_json(self.path)
            except (OSError, ValueError):
                return False

            changed = False
            for entry in manifest.get("cases") or []:
                if not isinstance(entry, dict):
                    continue
                entry_cid = normalize_case_id(entry.get("case_id"))
                entry_raw_cid = normalize_case_id(entry.get("raw_case_id"))
                if target_cid not in (entry_cid, entry_raw_cid):
                    continue
                if expected_generation is not None and entry.get("capture_generation") != expected_generation:
                    continue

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
                        resolved_cid = entry_cid or target_cid
                        settle_png = os.path.join(self.run_dir, "cases", resolved_cid, "settle_check.png")
                        stale_required = bool(entry.get("stale_check_required")) or os.path.isfile(settle_png)
                        entry["integrity_verified"] = bool(
                            entry.get("inputs_check_passed") and (not stale_required or entry.get("stale_check_passed"))
                        )
                changed = True

            if changed:
                save_json(self.path, manifest)
            return changed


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

    def update_manifest_case(self, *, failed_reason: str | None = None, check_key: str | None = None) -> None:
        """Record pass/fail integrity state on the matching case entry in `run_manifest.json`."""
        if not self.update_manifest or not self.run_dir or not self.case_id:
            return
        RunManifestStore(self.run_dir).record_integrity_check(
            self.case_id, failed_reason=failed_reason, check_key=check_key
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

    @classmethod
    def _check_probe_alignment(
        cls, test_events: list[dict[str, Any]], probe_jsonl_path: str, tolerance_sec: float
    ) -> list[str]:
        intervals = _parse_probe_intervals(probe_jsonl_path)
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
        self, ok: bool, setup_events: int, test_events_count: int, violations: list[str]
    ) -> dict[str, Any]:
        self.update_manifest_case(
            check_key="inputs_check_passed" if ok else None,
            failed_reason=None if ok else "hardware_input_unavailable",
        )
        return {
            "ok": ok, "setup_events": setup_events, "test_events": test_events_count,
            "failure_reason": None if ok else "hardware_input_unavailable", "violations": violations,
        }

    def check_input_events(
        self, input_events_path: str, *, probe_jsonl_path: str | None = None,
        tolerance_sec: float = 1.0, allow_static: bool = False,
    ) -> dict[str, Any]:
        """Fail-closed validation of `input_events.jsonl` against the Input Event Contract."""
        if not os.path.isfile(input_events_path):
            if allow_static:
                return self._input_check_result(True, 0, 0, [])
            return self._input_check_result(False, 0, 0, [f"Missing input_events.jsonl at '{input_events_path}'."])

        violations: list[str] = []
        if probe_jsonl_path is not None and not os.path.isfile(probe_jsonl_path):
            violations.append(f"Requested probe log not found at '{probe_jsonl_path}'.")

        setup_count, test_events, parse_violations = self._parse_input_events(input_events_path)
        violations.extend(parse_violations)
        if not allow_static and not test_events:
            violations.append("Zero phase='test' input events recorded in input_events.jsonl.")
        if probe_jsonl_path and os.path.isfile(probe_jsonl_path):
            violations.extend(self._check_probe_alignment(test_events, probe_jsonl_path, tolerance_sec))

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
) -> dict[str, Any]:
    verifier = CaptureIntegrityVerifier(run_dir=run_dir, case_id=case_id, update_manifest=update_manifest)
    return verifier.check_input_events(
        input_events_path, probe_jsonl_path=probe_jsonl_path, tolerance_sec=tolerance_sec, allow_static=allow_static,
    )
