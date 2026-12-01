#!/usr/bin/env python3
"""
Synchronized macOS screen capture, AppKit probe injection, and run layout helper.

Writes the standard `auto-refine` capture structure under `.auto-refine/runs/`:
  <task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/run-<N>/cases/<case_id>/

Uses strictly native ScreenCaptureKit via `AutoRefineMacRecorder` (`SCStream` +
`AVAssetWriter`, `target_fps: 60`), anchored to `CLOCK_UPTIME_RAW` via Frame-0
`CMSampleBufferGetPresentationTimeStamp` stdout handshake to align with
`AutoRefineMacContinuityProbe.m` (`CACurrentMediaTime()`).
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime, timezone
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import record_ios_probe  # noqa: E402


NATIVE_RECORDER_BACKEND = "native-sck"


def has_screen_capture_permission() -> bool:
    """Return True when the current process holds macOS Screen Recording permission."""
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        preflight = cg.CGPreflightScreenCaptureAccess
        preflight.restype = ctypes.c_bool
        return bool(preflight())
    except (OSError, AttributeError):
        return False


def ensure_native_recorder_binary() -> str:
    """Compile (if stale) and return the cached `AutoRefineMacRecorder` binary path."""
    import build_macos_probe  # local module in core/scripts

    info = build_macos_probe.build_macos_recorder()
    return str(info["binary_path"])


def _terminate_proc(proc: subprocess.Popen[str]) -> None:
    """Terminate a subprocess gracefully, falling back to SIGKILL if it hangs."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)


def record_macos_case(
    run_dir: str,
    case_id: str,
    command: list[str],
    probe_dylib: str | None = None,
    auto_build_probe: bool = False,
    probe_mode: str = "direct",
    settle_after_sec: float = 0.25,
    lead_in_sec: float = 0.20,
    startup_timeout_sec: float = 15.0,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Record one macOS UI test case into `<run_dir>/cases/<case_id>/` strictly
    using `AutoRefineMacRecorder` (`native-sck`), injecting the
    `AutoRefineMacContinuityProbe` dylib and registering `run_manifest.json`.
    """
    if not command:
        raise ValueError("A target command is required after `--`.")

    if not has_screen_capture_permission():
        raise RuntimeError(
            "macOS Screen Recording permission is required for native ScreenCaptureKit "
            "capture (AutoRefineMacRecorder). Grant Screen Recording permission in "
            "System Settings > Privacy & Security > Screen & System Audio Recording, "
            "or pre-bake it into the macOS VM image."
        )

    if probe_mode not in ("direct", "harness", "off"):
        raise ValueError(f"Unsupported probe mode: {probe_mode}")

    run_abs = os.path.abspath(run_dir)
    case_slug = record_ios_probe.slugify(case_id, "case")
    case_dir = os.path.join(run_abs, "cases", case_slug)
    os.makedirs(case_dir, exist_ok=True)

    video_path = os.path.join(case_dir, "video.mp4")
    meta_path = os.path.join(case_dir, "recording_meta.json")
    probe_log_path = os.path.join(case_dir, "probe.jsonl")
    test_log_path = os.path.join(case_dir, "test.log")

    resolved_dylib: str | None = os.path.abspath(probe_dylib) if probe_dylib else None
    if auto_build_probe and not resolved_dylib:
        import build_macos_probe  # local module in core/scripts

        info = build_macos_probe.build_macos_probe()
        resolved_dylib = str(info["dylib_path"])

    for stale in (probe_log_path, video_path, meta_path):
        if os.path.exists(stale) or os.path.islink(stale):
            os.remove(stale)

    probe_active = bool(resolved_dylib and probe_mode != "off")
    cmd_env = os.environ.copy()
    if extra_env:
        cmd_env.update(extra_env)
    cmd_env["AUTO_REFINE_CASE_ID"] = case_slug
    cmd_env["AUTO_REFINE_CASE_DIR"] = case_dir
    if probe_active:
        assert resolved_dylib is not None
        cmd_env["AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
        cmd_env["AUTO_REFINE_PROBE_LOG"] = probe_log_path
        if probe_mode == "direct":
            existing_dyld = cmd_env.get("DYLD_INSERT_LIBRARIES", "").strip()
            cmd_env["DYLD_INSERT_LIBRARIES"] = (
                f"{resolved_dylib}:{existing_dyld}" if existing_dyld else resolved_dylib
            )

    recorder_notes: dict[str, Any] = {}
    native_bin = ensure_native_recorder_binary()
    t_before_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
    rec_proc = subprocess.Popen(
        [native_bin, video_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert rec_proc.stdout is not None

    handshake_event = threading.Event()
    handshake_holder: list[str] = []

    def _read_handshake() -> None:
        assert rec_proc.stdout is not None
        try:
            line = rec_proc.stdout.readline()
        except Exception:
            line = ""
        handshake_holder.append(line.strip())
        handshake_event.set()

    reader_thread = threading.Thread(target=_read_handshake, daemon=True)
    reader_thread.start()

    handshake_ok = handshake_event.wait(timeout=startup_timeout_sec)
    t_after_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
    handshake_line = handshake_holder[0] if handshake_holder else ""
    early_rc = rec_proc.poll()

    if not handshake_ok or not handshake_line or early_rc is not None:
        _terminate_proc(rec_proc)
        reader_thread.join(timeout=1.0)
        err_tail = rec_proc.stderr.read().strip() if rec_proc.stderr else ""
        raise RuntimeError(
            f"{NATIVE_RECORDER_BACKEND} failed Frame-0 startup handshake "
            f"(timed_out={not handshake_ok}, rc={rec_proc.poll()}, "
            f"line={handshake_line!r}, stderr={err_tail!r})"
        )

    try:
        ack_payload = json.loads(handshake_line)
    except ValueError as exc:
        _terminate_proc(rec_proc)
        raise RuntimeError(f"Invalid {NATIVE_RECORDER_BACKEND} handshake JSON: {handshake_line!r}") from exc

    if ack_payload.get("event") != "recording_started" or "frame0_media_time" not in ack_payload:
        _terminate_proc(rec_proc)
        raise RuntimeError(f"Unexpected {NATIVE_RECORDER_BACKEND} handshake payload: {ack_payload!r}")

    frame0_media = float(ack_payload["frame0_media_time"])
    if not (t_before_start - 0.1 <= frame0_media <= t_after_start + 0.1):
        _terminate_proc(rec_proc)
        raise RuntimeError(
            f"{NATIVE_RECORDER_BACKEND} Frame-0 timestamp {frame0_media} outside handshake bracket "
            f"[{t_before_start}, {t_after_start}]"
        )
    record_start_media_time = frame0_media
    recorder_notes["handshake"] = ack_payload

    if lead_in_sec > 0.0:
        time.sleep(lead_in_sec)

    cmd_proc = subprocess.run(
        command,
        env=cmd_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    with open(test_log_path, "w", encoding="utf-8") as fh:
        fh.write(cmd_proc.stdout or "")

    if settle_after_sec > 0.0:
        time.sleep(settle_after_sec)

    early_stop_rc = rec_proc.poll()
    if early_stop_rc is not None:
        err_tail = rec_proc.stderr.read().strip() if rec_proc.stderr else ""
        raise RuntimeError(
            f"{NATIVE_RECORDER_BACKEND} exited unexpectedly before SIGINT (rc={early_stop_rc}, stderr={err_tail!r})"
        )

    t_before_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
    rec_proc.send_signal(signal.SIGINT)
    try:
        stop_rc = rec_proc.wait(timeout=15.0)
    except subprocess.TimeoutExpired as exc:
        _terminate_proc(rec_proc)
        raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} timed out finalizing {video_path}") from exc
    t_after_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
    err_tail = rec_proc.stderr.read().strip() if rec_proc.stderr else ""
    recorder_notes["native_stderr"] = err_tail
    if stop_rc != 0:
        raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} failed on stop (rc={stop_rc}, stderr={err_tail!r})")

    if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        raise RuntimeError(f"Recorded video is missing or empty ({video_path}); details={recorder_notes}")

    if probe_active and not record_ios_probe._has_valid_probe_init(probe_log_path):
        raise RuntimeError(
            f"Probe was enabled (mode={probe_mode}) for case '{case_slug}', "
            f"but '{probe_log_path}' (AUTO_REFINE_PROBE_LOG) is missing a valid probe_init event. "
            f"Verify DYLD_INSERT_LIBRARIES and AUTO_REFINE_PROBE_LOG forwarding, and inspect '{test_log_path}'."
        )

    rec_meta = {
        "case_id": case_slug,
        "platform": "macos",
        "recorder": NATIVE_RECORDER_BACKEND,
        "target_fps": 60,
        "clock_domain": "CLOCK_UPTIME_RAW",
        "t_request_media_time": t_before_start,
        "record_start_media_time": record_start_media_time,
        "t_ack_media_time": t_after_start,
        "t_before_start": t_before_start,
        "t_after_start": t_after_start,
        "t_before_stop": t_before_stop,
        "t_after_stop": t_after_stop,
        "video_file": "video.mp4",
        "probe_enabled": probe_active,
        "probe_mode": probe_mode,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(rec_meta, fh, indent=2)
        fh.write("\n")

    rel_case = os.path.join("cases", case_slug)
    case_entry: dict[str, Any] = {
        "case_id": case_slug,
        "exit_code": cmd_proc.returncode,
        "video": os.path.join(rel_case, "video.mp4"),
        "recording_meta": os.path.join(rel_case, "recording_meta.json"),
        "test_log": os.path.join(rel_case, "test.log"),
        "probe_log": os.path.join(rel_case, "probe.jsonl") if os.path.isfile(probe_log_path) else None,
    }

    manifest = record_ios_probe._load_or_init_manifest(run_abs, platform="macos", udid=NATIVE_RECORDER_BACKEND)
    cases = [c for c in manifest.get("cases", []) if c.get("case_id") != case_slug]
    cases.append(case_entry)
    manifest["cases"] = cases
    with open(os.path.join(run_abs, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    return {
        "run_dir": run_abs,
        "case": case_entry,
        "recorder": NATIVE_RECORDER_BACKEND,
        "record_start_media_time": record_start_media_time,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manage isolated auto-refine session directories and synchronized macOS capture."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-session", help="Initialize or advance a session directory to run-N.")
    p_init.add_argument("--runs-root", default=os.path.join(".auto-refine", "runs"))
    p_init.add_argument("--session-dir", default=None, help="Existing session dir to allocate next run-N in.")
    p_init.add_argument("--task", required=True, help="Task name slug source.")
    p_init.add_argument("--product", required=True, help="Product or target name.")
    p_init.add_argument("--platform", default="macos", help="Target platform (default: macos).")
    p_init.add_argument("--tz", default="UTC", help="Timezone for session ID timestamp (default: UTC).")
    p_init.add_argument("--device", default="pilot-macos27", help="Optional host/VM device label.")

    p_rec = sub.add_parser("record-case", help="Record one macOS UI case into run-N/cases/<case_id>/.")
    p_rec.add_argument("--run-dir", required=True, help="Target run-N directory path.")
    p_rec.add_argument("--case-id", required=True, help="Test case identifier.")
    p_rec.add_argument("--probe-dylib", default=None, help="Optional path to AutoRefineMacContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile/cache the macOS probe dylib.")
    p_rec.add_argument(
        "--probe-mode",
        default="direct",
        choices=["direct", "harness", "off"],
        help="direct exports DYLD_INSERT_LIBRARIES to command; harness sets AUTO_REFINE_PROBE_DYLIB/LOG only.",
    )
    p_rec.add_argument("--settle-after", type=float, default=0.25, help="Seconds to wait after exit before stop.")
    p_rec.add_argument("--lead-in", type=float, default=0.20, help="Seconds to wait after recording start.")
    p_rec.add_argument(
        "--startup-timeout-sec",
        type=float,
        default=15.0,
        help="Seconds to wait for AutoRefineMacRecorder Frame-0 startup handshake (default: 15.0).",
    )
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Target command prefixed with `--`.")

    args = parser.parse_args()
    if args.cmd == "init-session":
        manifest = record_ios_probe.init_session_and_run(
            runs_root=args.runs_root,
            task=args.task,
            product=args.product,
            platform=args.platform,
            tz_name=args.tz,
            session_dir=args.session_dir,
            device=args.device,
        )
        print(json.dumps(manifest, indent=2))
        return 0

    if args.cmd == "record-case":
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("record-case requires a target command after `--`.")
        res = record_macos_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            command=cmd,
            probe_dylib=args.probe_dylib,
            auto_build_probe=args.auto_build_probe,
            probe_mode=args.probe_mode,
            settle_after_sec=args.settle_after,
            lead_in_sec=args.lead_in,
            startup_timeout_sec=args.startup_timeout_sec,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
