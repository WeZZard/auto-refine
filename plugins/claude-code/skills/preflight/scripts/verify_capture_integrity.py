#!/usr/bin/env python3
"""
Capture integrity verifier for ui-capture runs:
  1. `check-stale`: compares the recorded video's true final frame against an
     independent settle screenshot (`settle_check.png`) using both whole-frame
     mean L1 and localized 8x8 tile L1, failing closed as `capture_stale` (`19`)
     when either diverges.
  2. `check-inputs`: enforces the Input Event Contract on `input_events.jsonl`,
     failing closed (`18`) on missing/empty/setup-only logs (unless `--allow-static`),
     missing `--probe-jsonl`, unknown paths/classes, failed driver results,
     non-text `accessibility` paths, or missing probe intervals.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Any

EXIT_INPUT_UNAVAILABLE = 18
EXIT_CAPTURE_STALE = 19

ALLOWED_INPUT_PATHS = {"hardware", "xcuitest", "simulator_control", "browser", "accessibility"}
ALLOWED_INPUT_CLASSES = {
    "pointer",
    "mouse",
    "keys",
    "keyboard",
    "touches",
    "gestures",
    "trackpad",
    "device_controls",
    "motion",
    "shake",
    "browser",
    "typing_text",
    "typing",
    "text",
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


def _decode_rgb_96(image_path: str) -> bytes | None:
    if not shutil.which("ffmpeg") or not os.path.isfile(image_path):
        return None
    proc = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            image_path,
            "-frames:v",
            "1",
            "-vf",
            "scale=96:96:flags=area",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=False,
    )
    expected = 96 * 96 * 3
    if proc.returncode != 0 or len(proc.stdout) != expected:
        return None
    return proc.stdout


def _extract_last_video_frame(video_path: str, dst_png: str) -> bool:
    """
    Extract the true final decoded frame of `video_path` into `dst_png`.
    Never falls back to the first frame; returns False if the final frame cannot be decoded.
    """
    if not shutil.which("ffmpeg") or not os.path.isfile(video_path):
        return False

    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-sseof",
            "-1.0",
            "-i",
            video_path,
            "-update",
            "1",
            "-q:v",
            "2",
            dst_png,
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0 and os.path.isfile(dst_png) and os.path.getsize(dst_png) > 0:
        return True

    if shutil.which("ffprobe"):
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-count_frames",
                "-show_entries",
                "stream=nb_read_frames",
                "-of",
                "default=nokey=1:noprint_wrappers=1",
                video_path,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        raw_cnt = (probe.stdout or "").strip()
        if probe.returncode == 0 and raw_cnt.isdigit() and int(raw_cnt) >= 1:
            last_idx = int(raw_cnt) - 1
            proc_exact = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    video_path,
                    "-vf",
                    f"select='eq(n\\,{last_idx})'",
                    "-frames:v",
                    "1",
                    dst_png,
                ],
                capture_output=True,
                check=False,
            )
            if proc_exact.returncode == 0 and os.path.isfile(dst_png) and os.path.getsize(dst_png) > 0:
                return True

    proc_rev = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            video_path,
            "-vf",
            "reverse",
            "-frames:v",
            "1",
            dst_png,
        ],
        capture_output=True,
        check=False,
    )
    return proc_rev.returncode == 0 and os.path.isfile(dst_png) and os.path.getsize(dst_png) > 0


def _update_manifest_case(
    run_dir: str | None,
    case_id: str | None,
    *,
    failed_reason: str | None = None,
    check_key: str | None = None,
) -> None:
    if not run_dir or not case_id:
        return
    manifest_path = os.path.join(os.path.abspath(run_dir), "run_manifest.json")
    if not os.path.isfile(manifest_path):
        return
    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
    except (OSError, ValueError):
        return
    changed = False
    for entry in manifest.get("cases") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("case_id") == case_id or entry.get("raw_case_id") == case_id:
            if failed_reason:
                entry["status"] = "failed"
                entry["failure_reason"] = failed_reason
                entry["integrity_verified"] = False
            elif check_key:
                entry[check_key] = True
                if entry.get("status") != "failed" and not entry.get("failure_reason"):
                    entry["integrity_verified"] = True
            changed = True
    if changed:
        tmp = f"{manifest_path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, manifest_path)


def _compute_max_tile_l1_96(rgb_a: bytes, rgb_b: bytes, tiles: int = 8) -> float:
    """Compute maximum per-tile mean L1 across an `8x8` grid of `12x12` pixel tiles."""
    size = 96
    tile_px = size // tiles
    max_tile = 0.0
    for ty in range(tiles):
        for tx in range(tiles):
            tile_sum = 0
            count = 0
            for y in range(ty * tile_px, (ty + 1) * tile_px):
                row_off = y * size * 3
                for x in range(tx * tile_px, (tx + 1) * tile_px):
                    off = row_off + x * 3
                    tile_sum += (
                        abs(rgb_a[off] - rgb_b[off])
                        + abs(rgb_a[off + 1] - rgb_b[off + 1])
                        + abs(rgb_a[off + 2] - rgb_b[off + 2])
                    )
                    count += 3
            if count > 0:
                max_tile = max(max_tile, tile_sum / count)
    return round(max_tile, 3)


def check_stale_frame(
    video_path: str,
    reference_image_path: str,
    max_mean_l1: float = 12.0,
    max_block_l1: float = 28.0,
    run_dir: str | None = None,
    case_id: str | None = None,
) -> dict[str, Any]:
    """
    Compare the true final frame of `video_path` against `reference_image_path`
    using both global mean L1 and localized 8x8 tile L1.
    """
    with tempfile.TemporaryDirectory() as tmp:
        last_png = os.path.join(tmp, "last_video_frame.png")
        if not _extract_last_video_frame(video_path, last_png):
            _update_manifest_case(run_dir, case_id, failed_reason="capture_stale")
            return {
                "ok": False,
                "mean_l1": None,
                "max_tile_l1": None,
                "failure_reason": "capture_stale",
                "detail": f"Could not decode final frame from {video_path}.",
            }
        rgb_vid = _decode_rgb_96(last_png)
        rgb_ref = _decode_rgb_96(reference_image_path)
        if rgb_vid is None or rgb_ref is None:
            _update_manifest_case(run_dir, case_id, failed_reason="capture_stale")
            return {
                "ok": False,
                "mean_l1": None,
                "max_tile_l1": None,
                "failure_reason": "capture_stale",
                "detail": "Could not decode video last frame or settle screenshot for comparison.",
            }

        total_diff = sum(abs(a - b) for a, b in zip(rgb_vid, rgb_ref))
        mean_l1 = round(total_diff / len(rgb_vid), 3)
        max_tile_l1 = _compute_max_tile_l1_96(rgb_vid, rgb_ref, tiles=8)
        if mean_l1 > max_mean_l1 or max_tile_l1 > max_block_l1:
            _update_manifest_case(run_dir, case_id, failed_reason="capture_stale")
            return {
                "ok": False,
                "mean_l1": mean_l1,
                "max_mean_l1": max_mean_l1,
                "max_tile_l1": max_tile_l1,
                "max_block_l1": max_block_l1,
                "failure_reason": "capture_stale",
                "detail": (
                    f"Final video frame differs from independent settle capture "
                    f"(mean L1 {mean_l1} vs {max_mean_l1}, max tile L1 {max_tile_l1} vs {max_block_l1})."
                ),
            }
        _update_manifest_case(run_dir, case_id, check_key="stale_check_passed")
        return {
            "ok": True,
            "mean_l1": mean_l1,
            "max_mean_l1": max_mean_l1,
            "max_tile_l1": max_tile_l1,
            "max_block_l1": max_block_l1,
            "failure_reason": None,
        }


def _parse_probe_intervals(probe_jsonl_path: str) -> list[dict[str, Any]]:
    intervals: list[dict[str, Any]] = []
    open_windows: dict[Any, dict[str, Any]] = {}
    with open(probe_jsonl_path, "r", encoding="utf-8") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            etype = ev.get("type")
            wid = ev.get("window_id")
            if etype == "window_start":
                open_windows[wid] = {
                    "start": float(ev.get("media_time") or 0.0),
                    "categories": {str(ev.get("reason") or "")},
                }
            elif etype == "signal_change" and wid in open_windows:
                cat = str(ev.get("category") or "")
                if cat:
                    open_windows[wid]["categories"].add(cat)
            elif etype == "window_end":
                w = open_windows.pop(wid, None)
                start_t = float(ev.get("start_media_time") or (w["start"] if w else 0.0))
                end_t = float(ev.get("close_media_time") or ev.get("end_media_time") or start_t)
                cats = set(w["categories"]) if w else set()
                for r in ev.get("reasons") or []:
                    cats.add(str(r))
                intervals.append({"start": start_t, "end": end_t, "categories": cats})
    for w in open_windows.values():
        intervals.append({"start": w["start"], "end": w["start"] + 5.0, "categories": w["categories"]})
    return intervals


def _driver_result_failed(res: Any) -> bool:
    if res is None:
        return True
    if isinstance(res, bool):
        return not res
    if isinstance(res, str):
        low = res.strip().lower()
        return low in ("", "error", "failed", "fail", "timeout", "unavailable") or low.startswith("error:")
    if isinstance(res, dict):
        if res.get("error") or res.get("ok") is False or res.get("success") is False:
            return True
        st = str(res.get("status") or "").strip().lower()
        if st in ("error", "failed", "fail", "timeout", "unavailable"):
            return True
    return False


def check_input_events(
    input_events_path: str,
    probe_jsonl_path: str | None = None,
    tolerance_sec: float = 1.0,
    run_dir: str | None = None,
    case_id: str | None = None,
    allow_static: bool = False,
) -> dict[str, Any]:
    """
    Fail-closed validation of `input_events.jsonl`:
      - Missing or empty `input_events.jsonl` fails closed unless `allow_static=True`.
      - Explicitly supplied `--probe-jsonl` that does not exist on disk fails closed.
      - Every `phase: "test"` event requires valid `t`, `class`, `path`, non-error `result`,
        forbids non-text `accessibility`, and matches a recorded probe interval when `probe.jsonl` is provided.
    """
    violations: list[str] = []
    if not os.path.isfile(input_events_path):
        if allow_static:
            _update_manifest_case(run_dir, case_id, check_key="inputs_check_passed")
            return {"ok": True, "setup_events": 0, "test_events": 0, "failure_reason": None, "violations": []}
        violations.append(f"Missing input_events.jsonl at '{input_events_path}'.")
        _update_manifest_case(run_dir, case_id, failed_reason="hardware_input_unavailable")
        return {
            "ok": False,
            "setup_events": 0,
            "test_events": 0,
            "failure_reason": "hardware_input_unavailable",
            "violations": violations,
        }

    if probe_jsonl_path is not None and not os.path.isfile(probe_jsonl_path):
        violations.append(f"Requested probe log not found at '{probe_jsonl_path}'.")

    setup_count = 0
    test_events: list[dict[str, Any]] = []
    prev_t: float | None = None

    with open(input_events_path, "r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                ev = json.loads(raw)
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

            if _driver_result_failed(ev.get("result")):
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
            elif inp_path == "accessibility" and inp_class not in ("typing_text", "typing", "text"):
                violations.append(
                    f"Line {line_no}: forbidden accessibility input path for test class '{inp_class}' "
                    f"(target: {ev.get('target')!r})."
                )

    if not allow_static and len(test_events) == 0:
        violations.append("Zero phase='test' input events recorded in input_events.jsonl.")

    if probe_jsonl_path and os.path.isfile(probe_jsonl_path):
        intervals = _parse_probe_intervals(probe_jsonl_path)
        for idx, ev in enumerate(test_events, start=1):
            inp_class = str(ev.get("class") or "").strip().lower()
            inp_path = str(ev.get("path") or "").strip().lower()
            if inp_path in ("accessibility", "browser") or inp_class in ("device_controls", "motion", "shake"):
                continue
            raw_t = ev.get("t")
            if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)):
                continue
            t_ev = float(raw_t)
            allowed_cats = INPUT_CLASS_TO_PROBE_CATEGORIES.get(inp_class)
            matched = False
            for iv in intervals:
                if (iv["start"] - tolerance_sec) <= t_ev <= (iv["end"] + tolerance_sec):
                    if not allowed_cats or (iv["categories"] & allowed_cats):
                        matched = True
                        break
            if not matched:
                violations.append(
                    f"Test input #{idx} (class='{inp_class}', t={t_ev:.3f}) has no matching probe interval."
                )

    if violations:
        _update_manifest_case(run_dir, case_id, failed_reason="hardware_input_unavailable")
        return {
            "ok": False,
            "setup_events": setup_count,
            "test_events": len(test_events),
            "failure_reason": "hardware_input_unavailable",
            "violations": violations,
        }

    _update_manifest_case(run_dir, case_id, check_key="inputs_check_passed")
    return {
        "ok": True,
        "setup_events": setup_count,
        "test_events": len(test_events),
        "failure_reason": None,
        "violations": [],
    }


def cmd_check_stale(args: argparse.Namespace) -> int:
    res = check_stale_frame(
        video_path=args.video,
        reference_image_path=args.reference_image,
        max_mean_l1=args.max_mean_l1,
        max_block_l1=args.max_block_l1,
        run_dir=args.run_dir,
        case_id=args.case_id,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else EXIT_CAPTURE_STALE


def cmd_check_inputs(args: argparse.Namespace) -> int:
    res = check_input_events(
        input_events_path=args.input_events,
        probe_jsonl_path=args.probe_jsonl,
        tolerance_sec=args.tolerance_sec,
        run_dir=args.run_dir,
        case_id=args.case_id,
        allow_static=args.allow_static,
    )
    print(json.dumps(res, indent=2))
    return 0 if res["ok"] else EXIT_INPUT_UNAVAILABLE


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Verify capture frame freshness and input-event delivery.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_st = sub.add_parser("check-stale", help="Fail with exit 19 (capture_stale) when video final frame diverges from settle screenshot.")
    p_st.add_argument("--video", required=True)
    p_st.add_argument("--reference-image", required=True)
    p_st.add_argument("--max-mean-l1", type=float, default=12.0)
    p_st.add_argument("--max-block-l1", type=float, default=28.0)
    p_st.add_argument("--run-dir", default=None)
    p_st.add_argument("--case-id", default=None)
    p_st.set_defaults(func=cmd_check_stale)

    p_in = sub.add_parser("check-inputs", help="Fail with exit 18 (hardware_input_unavailable) when test inputs break the contract.")
    p_in.add_argument("--input-events", required=True)
    p_in.add_argument("--probe-jsonl", default=None)
    p_in.add_argument("--tolerance-sec", type=float, default=1.0)
    p_in.add_argument("--run-dir", default=None)
    p_in.add_argument("--case-id", default=None)
    p_in.add_argument("--allow-static", action="store_true", help="Allow static-only inspection cases with zero test input events.")
    p_in.set_defaults(func=cmd_check_inputs)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
