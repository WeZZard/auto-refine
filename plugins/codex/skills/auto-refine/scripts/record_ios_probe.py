#!/usr/bin/env python3
"""
Synchronized iOS screen capture, probe injection, and session/run layout helper.

Allocates isolated session directories under `.auto-refine/runs/`:
  <task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/run-<N>/

Records synchronized iOS Simulator video while recording `CLOCK_UPTIME_RAW`
(`time.clock_gettime(time.CLOCK_UPTIME_RAW)`) on the exact `"Recording started"`
signal, matching `CACurrentMediaTime()` inside the iOS Simulator with zero drift.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)


def slugify(text: str, fallback: str = "item") -> str:
    """Normalize arbitrary names into lowercase ASCII hyphenated slugs."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return cleaned or fallback


def format_session_id(
    task: str,
    product: str,
    platform: str,
    tz_name: str = "UTC",
    now: datetime | None = None,
) -> str:
    """Format `<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>`."""
    t_slug = slugify(task, "task")
    p_slug = slugify(product, "product")
    plat_slug = slugify(platform, "platform")

    base_dt = now if now is not None else datetime.now(timezone.utc)
    if base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=timezone.utc)

    tz_clean = tz_name.strip()
    if tz_clean.upper() in ("UTC", "Z", "ETC/UTC"):
        localized = base_dt.astimezone(timezone.utc)
        stamp = localized.strftime("%Y%m%dT%H%M%SZ")
    else:
        localized = base_dt.astimezone(ZoneInfo(tz_clean))
        stamp = localized.strftime("%Y%m%dT%H%M%S%z")

    return f"{t_slug}-{p_slug}-{plat_slug}-{stamp}"


def allocate_next_run_dir(session_dir: str) -> tuple[int, str]:
    """Create and return `(run_index, run_dir)` for `run-1`, `run-2`, ... inside `session_dir`."""
    os.makedirs(session_dir, exist_ok=True)
    run_re = re.compile(r"^run-([1-9][0-9]*)$")

    while True:
        existing: list[int] = []
        for entry in os.listdir(session_dir):
            m = run_re.match(entry)
            if m and os.path.isdir(os.path.join(session_dir, entry)):
                existing.append(int(m.group(1)))
        next_idx = max(existing, default=0) + 1
        candidate = os.path.join(session_dir, f"run-{next_idx}")
        try:
            os.makedirs(candidate, exist_ok=False)
            os.makedirs(os.path.join(candidate, "cases"), exist_ok=True)
            return (next_idx, os.path.abspath(candidate))
        except FileExistsError:
            continue


def init_session_and_run(
    runs_root: str,
    task: str,
    product: str,
    platform: str,
    tz_name: str = "UTC",
    session_dir: str | None = None,
    device: str = "",
) -> dict[str, Any]:
    """Initialize a session directory (if needed) and allocate its next `run-N` directory."""
    if session_dir:
        resolved_session = os.path.abspath(session_dir)
        session_id = os.path.basename(resolved_session)
    else:
        session_id = format_session_id(task=task, product=product, platform=platform, tz_name=tz_name)
        resolved_session = os.path.abspath(os.path.join(runs_root, session_id))

    run_index, run_dir = allocate_next_run_dir(resolved_session)
    manifest_path = os.path.join(run_dir, "run_manifest.json")
    manifest = {
        "session_id": session_id,
        "session_dir": resolved_session,
        "run_index": run_index,
        "run_dir": run_dir,
        "task": task,
        "product": product,
        "platform": platform,
        "device": device,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cases": [],
    }
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    return manifest


def _load_or_init_manifest(run_dir: str, platform: str = "ios", udid: str = "") -> dict[str, Any]:
    manifest_path = os.path.join(run_dir, "run_manifest.json")
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    run_abs = os.path.abspath(run_dir)
    base = os.path.basename(run_abs)
    m = re.match(r"^run-([1-9][0-9]*)$", base)
    run_index = int(m.group(1)) if m else 1
    session_dir = os.path.dirname(run_abs)
    return {
        "session_id": os.path.basename(session_dir),
        "session_dir": session_dir,
        "run_index": run_index,
        "run_dir": run_abs,
        "platform": platform,
        "device": udid,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cases": [],
    }


def record_ios_case(
    run_dir: str,
    case_id: str,
    udid: str,
    command: list[str],
    probe_dylib: str | None = None,
    auto_build_probe: bool = False,
    settle_after_sec: float = 0.25,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """
    Record an iOS Simulator test command with synchronized `CLOCK_UPTIME_RAW`
    metadata and optional `AutoRefineContinuityProbe` DYLD injection.
    """
    if not command:
        raise ValueError("A target command is required after `--`.")

    run_abs = os.path.abspath(run_dir)
    case_slug = slugify(case_id, "case")
    case_dir = os.path.join(run_abs, "cases", case_slug)
    os.makedirs(case_dir, exist_ok=True)

    video_path = os.path.join(case_dir, "video.mp4")
    meta_path = os.path.join(case_dir, "recording_meta.json")
    probe_log_path = os.path.join(case_dir, "probe.jsonl")
    test_log_path = os.path.join(case_dir, "test.log")

    resolved_dylib: str | None = os.path.abspath(probe_dylib) if probe_dylib else None
    if auto_build_probe and not resolved_dylib:
        import build_ios_probe  # local module in core/scripts

        info = build_ios_probe.build_ios_probe()
        resolved_dylib = str(info["dylib_path"])

    if os.path.exists(probe_log_path):
        os.remove(probe_log_path)

    rec_cmd = ["xcrun", "simctl", "io", udid, "recordVideo", "--codec=h264", "--force", video_path]
    rec_proc = subprocess.Popen(
        rec_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    started_event = threading.Event()
    stderr_lines: list[str] = []
    record_start_holder: list[float] = []

    def _drain_stderr() -> None:
        assert rec_proc.stderr is not None
        for raw_line in rec_proc.stderr:
            now_mono = time.clock_gettime(time.CLOCK_UPTIME_RAW)
            line = raw_line.strip()
            stderr_lines.append(line)
            if not started_event.is_set() and "Recording started" in line:
                record_start_holder.append(now_mono)
                started_event.set()

    drain_thread = threading.Thread(target=_drain_stderr, daemon=True)
    drain_thread.start()

    fallback_mono = time.clock_gettime(time.CLOCK_UPTIME_RAW)
    if not started_event.wait(timeout=5.0):
        record_start_media_time = fallback_mono
    else:
        record_start_media_time = record_start_holder[0]

    rec_meta = {
        "case_id": case_slug,
        "platform": "ios",
        "udid": udid,
        "clock_domain": "CLOCK_UPTIME_RAW",
        "record_start_media_time": record_start_media_time,
        "video_file": "video.mp4",
        "probe_enabled": bool(resolved_dylib),
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(rec_meta, fh, indent=2)
        fh.write("\n")

    cmd_env = os.environ.copy()
    if extra_env:
        cmd_env.update(extra_env)
    cmd_env["AUTO_REFINE_CASE_ID"] = case_slug
    cmd_env["AUTO_REFINE_CASE_DIR"] = case_dir
    cmd_env["AUTO_REFINE_PROBE_LOG"] = probe_log_path
    if resolved_dylib:
        cmd_env["SIMCTL_CHILD_DYLD_INSERT_LIBRARIES"] = resolved_dylib
        cmd_env["SIMCTL_CHILD_AUTO_REFINE_PROBE_LOG"] = probe_log_path

    # Allow 0.1s lead-in so frame 0 renders before test actions start.
    time.sleep(0.10)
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

    if rec_proc.poll() is None:
        rec_proc.send_signal(signal.SIGINT)
        try:
            rec_proc.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            rec_proc.terminate()
            rec_proc.wait(timeout=5.0)
    drain_thread.join(timeout=2.0)

    if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        raise RuntimeError(
            f"Recorded video is missing or empty ({video_path}); simctl stderr: {stderr_lines}"
        )

    rel_case = os.path.join("cases", case_slug)
    case_entry: dict[str, Any] = {
        "case_id": case_slug,
        "exit_code": cmd_proc.returncode,
        "video": os.path.join(rel_case, "video.mp4"),
        "recording_meta": os.path.join(rel_case, "recording_meta.json"),
        "test_log": os.path.join(rel_case, "test.log"),
        "probe_log": os.path.join(rel_case, "probe.jsonl") if os.path.isfile(probe_log_path) else None,
    }

    manifest = _load_or_init_manifest(run_abs, platform="ios", udid=udid)
    cases = [c for c in manifest.get("cases", []) if c.get("case_id") != case_slug]
    cases.append(case_entry)
    manifest["cases"] = cases
    with open(os.path.join(run_abs, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    return {
        "run_dir": run_abs,
        "case": case_entry,
        "record_start_media_time": record_start_media_time,
        "simctl_stderr": stderr_lines,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manage isolated auto-refine session/run directories and synchronized iOS capture."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-session", help="Initialize or advance a session directory to run-N.")
    p_init.add_argument("--runs-root", default=os.path.join(".auto-refine", "runs"))
    p_init.add_argument("--session-dir", default=None, help="Existing session dir to allocate next run-N in.")
    p_init.add_argument("--task", required=True, help="Task name slug source (e.g. sheet-polish).")
    p_init.add_argument("--product", required=True, help="Product or target name (e.g. artifactsdrop).")
    p_init.add_argument("--platform", required=True, help="Target platform (e.g. ios, ipados, macos).")
    p_init.add_argument("--tz", default="UTC", help="Timezone for session ID timestamp (default: UTC).")
    p_init.add_argument("--device", default="", help="Optional device name or UDID metadata.")

    p_rec = sub.add_parser("record-case", help="Record one iOS Simulator test case into run-N/cases/<case_id>/ .")
    p_rec.add_argument("--run-dir", required=True, help="Target run-N directory path.")
    p_rec.add_argument("--case-id", required=True, help="Test case identifier.")
    p_rec.add_argument("--udid", default="booted", help="Booted Simulator UDID (default: booted).")
    p_rec.add_argument("--probe-dylib", default=None, help="Optional path to AutoRefineContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile/cache the probe dylib automatically.")
    p_rec.add_argument("--settle-after", type=float, default=0.25, help="Seconds to wait after test exit before SIGINT.")
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Target test command prefixed with `--`.")

    args = parser.parse_args()
    if args.cmd == "init-session":
        manifest = init_session_and_run(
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
            parser.error("record-case requires a test command after `--`.")
        res = record_ios_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            udid=args.udid,
            command=cmd,
            probe_dylib=args.probe_dylib,
            auto_build_probe=args.auto_build_probe,
            settle_after_sec=args.settle_after,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
