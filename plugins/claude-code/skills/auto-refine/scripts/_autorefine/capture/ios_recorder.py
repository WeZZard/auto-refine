"""Synchronized iOS Simulator video recording with `CLOCK_UPTIME_RAW` handshake and probe injection."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import signal
import subprocess
import threading
import time
from typing import Any

from _autorefine.capture.ios_doctor import resolve_simulator_display_profile
from _autorefine.capture.ios_probe_build import build_ios_probe
from _autorefine.capture.run_layout import has_valid_probe_init, load_or_init_manifest
from _autorefine.common.slugs import slugify


def resolve_probe_mode(requested: str, command: list[str], probe_enabled: bool) -> str:
    """Resolve mutually exclusive iOS probe injection mode (`off`, `xcuitest`, `direct`, or `auto`)."""
    if not probe_enabled:
        return "off"
    mode = requested.strip().lower()
    if mode == "off":
        return "off"
    if mode in ("xcuitest", "direct"):
        return mode
    if mode != "auto":
        raise ValueError(f"Unsupported probe mode: {requested}")
    basenames = [os.path.basename(tok) for tok in command[:4]]
    if "simctl" in basenames and "launch" in command[:5]:
        return "direct"
    return "xcuitest"


def simctl_stderr_has_error(stderr_lines: list[str]) -> str | None:
    """Return the first fatal recorder error line reported by `simctl recordVideo`, if any."""
    for raw in stderr_lines:
        low = raw.lower()
        if (
            "error stopping video recorder" in low
            or "invalid connection uuid" in low
            or "error domain=" in low
            or low.startswith("error:")
            or low.startswith("an error was encountered")
        ):
            return raw
    return None


def record_ios_case(
    run_dir: str,
    case_id: str,
    udid: str,
    command: list[str],
    probe_dylib: str | None = None,
    auto_build_probe: bool = False,
    settle_after_sec: float = 0.25,
    probe_mode: str = "auto",
    startup_timeout_sec: float = 15.0,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Record an iOS Simulator test command with strict `CLOCK_UPTIME_RAW` startup handshake."""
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
        info = build_ios_probe()
        resolved_dylib = str(info["dylib_path"])

    effective_probe_mode = resolve_probe_mode(
        requested=probe_mode,
        command=command,
        probe_enabled=bool(resolved_dylib),
    )

    for stale in (video_path, meta_path, probe_log_path):
        if os.path.exists(stale) or os.path.islink(stale):
            os.remove(stale)

    boot_res = subprocess.run(
        ["xcrun", "simctl", "bootstatus", udid, "-b"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if boot_res.returncode != 0:
        raise RuntimeError(
            f"Simulator {udid} failed bootstatus precheck (rc={boot_res.returncode}): "
            f"{boot_res.stderr.strip() or boot_res.stdout.strip()}"
        )

    rec_cmd = ["xcrun", "simctl", "io", udid, "recordVideo", "--codec=h264", "--force", video_path]
    t_request_media_time = time.clock_gettime(time.CLOCK_UPTIME_RAW)
    rec_proc = subprocess.Popen(rec_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, bufsize=1)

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

    handshake_ok = started_event.wait(timeout=startup_timeout_sec)
    if not handshake_ok or not record_start_holder or rec_proc.poll() is not None:
        if rec_proc.poll() is None:
            rec_proc.terminate()
            try:
                rec_proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rec_proc.kill()
                rec_proc.wait(timeout=2.0)
        drain_thread.join(timeout=2.0)
        raise RuntimeError(
            f"simctl recordVideo startup handshake failed for case '{case_slug}' "
            f"(handshake_ok={handshake_ok}, rc={rec_proc.poll()}, stderr={stderr_lines})"
        )

    record_start_media_time = record_start_holder[0]

    cmd_env = os.environ.copy()
    if extra_env:
        cmd_env.update(extra_env)
    for stale_key in list(cmd_env):
        if (
            stale_key.startswith("AUTOREFINE_")
            or stale_key == "TEST_RUNNER_DYLD_INSERT_LIBRARIES"
            or stale_key.startswith("SIMCTL_CHILD_DYLD_INSERT_LIBRARIES")
            or stale_key.startswith("SIMCTL_CHILD_AUTO_REFINE_")
            or stale_key.startswith("TEST_RUNNER_AUTO_REFINE_")
        ):
            del cmd_env[stale_key]

    cmd_env["AUTO_REFINE_CASE_ID"] = case_slug
    cmd_env["AUTO_REFINE_CASE_DIR"] = case_dir
    if effective_probe_mode != "off" and resolved_dylib:
        cmd_env["AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
        cmd_env["AUTO_REFINE_PROBE_LOG"] = probe_log_path
        if effective_probe_mode == "direct":
            cmd_env["SIMCTL_CHILD_DYLD_INSERT_LIBRARIES"] = resolved_dylib
            cmd_env["SIMCTL_CHILD_AUTO_REFINE_PROBE_LOG"] = probe_log_path
            for opt_key in ("AUTO_REFINE_PROBE_IDLE_GAP_MS", "AUTO_REFINE_PROBE_VERBOSE_TICKS"):
                if opt_key in cmd_env:
                    cmd_env[f"SIMCTL_CHILD_{opt_key}"] = cmd_env[opt_key]
        else:
            cmd_env["TEST_RUNNER_AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
            cmd_env["TEST_RUNNER_AUTO_REFINE_PROBE_LOG"] = probe_log_path
            for opt_key in ("AUTO_REFINE_PROBE_IDLE_GAP_MS", "AUTO_REFINE_PROBE_VERBOSE_TICKS"):
                if opt_key in cmd_env:
                    cmd_env[f"TEST_RUNNER_{opt_key}"] = cmd_env[opt_key]

    time.sleep(0.10)
    cmd_proc = subprocess.run(
        command, env=cmd_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False
    )
    with open(test_log_path, "w", encoding="utf-8") as fh:
        fh.write(cmd_proc.stdout or "")

    if settle_after_sec > 0.0:
        time.sleep(settle_after_sec)

    early_rc = rec_proc.poll()
    if early_rc is not None:
        drain_thread.join(timeout=2.0)
        raise RuntimeError(
            f"simctl recordVideo exited unexpectedly before SIGINT (rc={early_rc}, stderr={stderr_lines})"
        )

    rec_proc.send_signal(signal.SIGINT)
    try:
        rec_rc = rec_proc.wait(timeout=15.0)
    except subprocess.TimeoutExpired as exc:
        rec_proc.terminate()
        try:
            rec_proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            rec_proc.kill()
            rec_proc.wait(timeout=2.0)
        drain_thread.join(timeout=2.0)
        raise RuntimeError(
            f"simctl recordVideo timed out waiting for SIGINT finalization ({video_path}); stderr={stderr_lines}"
        ) from exc
    drain_thread.join(timeout=2.0)
    if rec_proc.stderr is not None:
        try:
            tail = rec_proc.stderr.read()
        except (OSError, ValueError):
            tail = ""
        if tail:
            for raw_line in tail.splitlines():
                line = raw_line.strip()
                if line:
                    stderr_lines.append(line)

    stderr_err = simctl_stderr_has_error(stderr_lines)
    if rec_rc != 0 or stderr_err is not None:
        raise RuntimeError(
            f"simctl recordVideo teardown failed (rc={rec_rc}, error={stderr_err!r}, stderr={stderr_lines})"
        )

    if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        raise RuntimeError(f"Recorded video is missing or empty ({video_path}); simctl stderr: {stderr_lines}")

    probe_active = effective_probe_mode != "off" and bool(resolved_dylib)
    if probe_active and not has_valid_probe_init(probe_log_path):
        raise RuntimeError(
            f"Probe was enabled (mode={effective_probe_mode}) for case '{case_slug}', "
            f"but '{probe_log_path}' is missing a valid probe_init event. "
            f"Verify XCUIApplication.launchEnvironment forwarding and inspect '{test_log_path}'."
        )

    t_stop_media_time = time.clock_gettime(time.CLOCK_UPTIME_RAW)
    display_profile = resolve_simulator_display_profile(udid, _bypass_run_mock=True)
    rec_meta: dict[str, Any] = {
        "case_id": case_slug,
        "platform": "ios",
        "udid": udid,
        "clock_domain": "CLOCK_UPTIME_RAW",
        "target_fps": 60,
        "t_request_media_time": t_request_media_time,
        "record_start_media_time": record_start_media_time,
        "t_stop_media_time": t_stop_media_time,
        "probe_mode": effective_probe_mode,
        "video_file": "video.mp4",
        "probe_enabled": probe_active,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if display_profile is not None:
        rec_meta["device_display"] = display_profile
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

    manifest = load_or_init_manifest(run_abs, platform="ios", udid=udid)
    cases = [c for c in manifest.get("cases", []) if c.get("case_id") != case_slug]
    cases.append(case_entry)
    manifest["cases"] = cases
    with open(os.path.join(run_abs, "run_manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    return {
        "run_dir": run_abs,
        "case": case_entry,
        "t_request_media_time": t_request_media_time,
        "record_start_media_time": record_start_media_time,
        "probe_mode": effective_probe_mode,
        "simctl_stderr": stderr_lines,
    }
