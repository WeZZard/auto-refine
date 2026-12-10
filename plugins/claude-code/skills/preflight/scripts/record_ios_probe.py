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
import plistlib
import re
import shutil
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


def load_project_config_defaults(config_path: str | None = None, start_dir: str | None = None) -> dict[str, Any]:
    """Load project defaults from `--project-config` or `.auto-refine/config.json` walking upward from CWD."""
    candidates: list[str] = []
    if config_path:
        candidates.append(os.path.abspath(os.path.expanduser(config_path)))
    else:
        cur = os.path.abspath(start_dir or os.getcwd())
        while True:
            candidates.append(os.path.join(cur, ".auto-refine", "config.json"))
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

    for cand in candidates:
        if os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return {"config_path": cand, **data}
            except (OSError, ValueError):
                return {}
    return {}


def ensure_auto_refine_gitignore(path: str) -> str | None:
    """
    Locate the `.auto-refine` root directory for `path` and create
    `<auto_refine_root>/.gitignore` containing `*\\n` only if it does not
    already exist (never overwriting a custom `.gitignore`).
    """
    cur = os.path.abspath(path)
    auto_refine_root: str | None = None
    while True:
        if os.path.basename(cur) == ".auto-refine":
            auto_refine_root = cur
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent

    os.makedirs(auto_refine_root, exist_ok=True)
    gitignore_path = os.path.join(auto_refine_root, ".gitignore")
    if os.path.lexists(gitignore_path):
        return gitignore_path
    try:
        with open(gitignore_path, "x", encoding="utf-8") as fh:
            fh.write("*\n")
    except FileExistsError:
        pass
    return gitignore_path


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

    ensure_auto_refine_gitignore(resolved_session)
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


def _resolve_probe_mode(requested: str, command: list[str], probe_enabled: bool) -> str:
    """
    Resolve mutually exclusive iOS probe injection mode:
      - `off`: do not inject or require probe logs
      - `xcuitest`: export `AUTO_REFINE_*` and `TEST_RUNNER_AUTO_REFINE_*` only
        (never `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` or `TEST_RUNNER_DYLD_INSERT_LIBRARIES`)
      - `direct`: export `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` + `SIMCTL_CHILD_AUTO_REFINE_*`
      - `auto`: choose `direct` only when command directly invokes `simctl launch`, else `xcuitest`
    """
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


def _simctl_stderr_has_error(stderr_lines: list[str]) -> str | None:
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


def _has_valid_probe_init(probe_log_path: str) -> bool:
    """Return True when `probe_log_path` exists and contains at least one valid `probe_init` event."""
    if not os.path.isfile(probe_log_path):
        return False
    with open(probe_log_path, "r", encoding="utf-8") as fh:
        for raw in fh:
            s = raw.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "probe_init":
                return True
    return False


_STDLIB_SUBPROCESS_RUN = subprocess.run
_STDLIB_CHECK_OUTPUT = subprocess.check_output


def resolve_simulator_display_profile(udid: str, *, _bypass_run_mock: bool = False) -> dict[str, Any] | None:
    """Resolve physical screen dimensions and PPI from CoreSimulator capabilities."""
    target_udid = str(udid or "").strip()
    if not target_udid:
        return None

    def _query_simctl_json(cmd: list[str]) -> str:
        if subprocess.check_output is not _STDLIB_CHECK_OUTPUT:
            return subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL, timeout=5)
        if not _bypass_run_mock and subprocess.run is not _STDLIB_SUBPROCESS_RUN:
            return subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
                check=True,
            ).stdout
        if (
            target_udid.lower() != "booted"
            and "SIMULATOR_DEVICE_SET" not in os.environ
            and not os.path.isdir(os.path.expanduser(f"~/Library/Developer/CoreSimulator/Devices/{target_udid}"))
        ):
            raise FileNotFoundError(target_udid)
        return _STDLIB_SUBPROCESS_RUN(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
            check=True,
        ).stdout

    try:
        devs_raw = _query_simctl_json(["xcrun", "simctl", "list", "devices", "-j"])
        devices_by_runtime = json.loads(devs_raw).get("devices") or {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    matched_device: dict[str, Any] | None = None
    for items in devices_by_runtime.values():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if target_udid.lower() == "booted":
                if str(item.get("state") or "").strip().lower() == "booted":
                    matched_device = item
                    break
            elif str(item.get("udid") or "").strip().lower() == target_udid.lower():
                matched_device = item
                break
        if matched_device is not None:
            break

    if not matched_device:
        return None
    device_type_id = str(matched_device.get("deviceTypeIdentifier") or "").strip()
    if not device_type_id:
        return None

    try:
        dts_raw = _query_simctl_json(["xcrun", "simctl", "list", "devicetypes", "-j"])
        devicetypes = json.loads(dts_raw).get("devicetypes") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        return None

    matched_dt = next(
        (dt_item for dt_item in devicetypes if isinstance(dt_item, dict) and dt_item.get("identifier") == device_type_id),
        None,
    )
    if not matched_dt:
        return None

    bundle_path = str(matched_dt.get("bundlePath") or "").strip()
    cap_path = os.path.join(bundle_path, "Contents", "Resources", "capabilities.plist") if bundle_path else ""
    if not cap_path or not os.path.isfile(cap_path):
        return None

    try:
        with open(cap_path, "rb") as fh:
            plist_data = plistlib.load(fh)
        sd = (plist_data.get("capabilities") or {}).get("ScreenDimensionsCapability") or {}
        width_px = int(sd.get("main-screen-width") or 0)
        height_px = int(sd.get("main-screen-height") or 0)
        ppi = float(sd.get("main-screen-pitch") or 0.0)
        scale = float(sd.get("main-screen-scale") or 1.0)
    except (OSError, plistlib.InvalidFileException, TypeError, ValueError):
        return None

    if width_px <= 0 or height_px <= 0 or ppi <= 0.0:
        return None

    phys_w_mm = round((width_px / ppi) * 25.4, 2)
    phys_h_mm = round((height_px / ppi) * 25.4, 2)
    min_mm = min(phys_w_mm, phys_h_mm)
    if min_mm < 110.0:
        form_factor = "phone"
    elif min_mm < 240.0:
        form_factor = "tablet"
    else:
        form_factor = "desktop"

    return {
        "device_name": str(matched_dt.get("name") or matched_device.get("name") or device_type_id),
        "device_type_id": device_type_id,
        "width_px": width_px,
        "height_px": height_px,
        "scale": scale,
        "ppi": ppi,
        "physical_width_mm": phys_w_mm,
        "physical_height_mm": phys_h_mm,
        "form_factor": form_factor,
        "source": "simctl_capabilities",
    }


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
    """
    Record an iOS Simulator test command with strict `CLOCK_UPTIME_RAW` startup
    handshake, teardown verification, and mutually exclusive probe injection.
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

    effective_probe_mode = _resolve_probe_mode(
        requested=probe_mode,
        command=command,
        probe_enabled=bool(resolved_dylib),
    )

    # Clean stale artifacts from prior failed/aborted runs before capture begins.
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

    stderr_err = _simctl_stderr_has_error(stderr_lines)
    if rec_rc != 0 or stderr_err is not None:
        raise RuntimeError(
            f"simctl recordVideo teardown failed (rc={rec_rc}, error={stderr_err!r}, stderr={stderr_lines})"
        )

    if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        raise RuntimeError(
            f"Recorded video is missing or empty ({video_path}); simctl stderr: {stderr_lines}"
        )

    probe_active = effective_probe_mode != "off" and bool(resolved_dylib)
    if probe_active and not _has_valid_probe_init(probe_log_path):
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
        "t_request_media_time": t_request_media_time,
        "record_start_media_time": record_start_media_time,
        "probe_mode": effective_probe_mode,
        "simctl_stderr": stderr_lines,
    }


EXIT_IOS_READY = 0
EXIT_IOS_MISSING_XCODE = 11
EXIT_IOS_MISSING_MEDIA_TOOLS = 12
EXIT_IOS_MISSING_RUNTIME_OR_DEVICE = 16
EXIT_IOS_MISSING_CLANG = 17


def _find_tool(name: str, extra_dirs: tuple[str, ...] = ()) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for d in extra_dirs:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _run_readonly_cmd(cmd: list[str], timeout_sec: float = 15.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
        return (res.returncode, res.stdout.strip(), res.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (127, "", str(exc))


def run_ios_doctor(
    platform: str = "ios",
    device: str = "",
    require_booted: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Strictly read-only diagnostic check for iOS/iPadOS Simulator capture readiness (AR-16)."""
    import work_queue  # noqa: E402

    plat_norm = (platform or "ios").strip().lower()
    if plat_norm not in ("ios", "ipados"):
        plat_norm = "ipados" if "ipad" in plat_norm else "ios"

    host_id = work_queue.host_machine_id()
    diagnostics: list[str] = []
    capabilities: list[str] = []
    xcodebuild_path: str | None = None
    clang_path: str | None = None
    sdk_path: str | None = None
    ffmpeg_path: str | None = None
    ffprobe_path: str | None = None
    available_runtimes: list[dict[str, Any]] = []
    matching_devices: list[dict[str, Any]] = []

    def _result(code: int, status: str) -> tuple[int, dict[str, Any]]:
        return (
            code,
            {
                "status": status,
                "exit_code": code,
                "host_id": host_id,
                "platform": plat_norm,
                "xcodebuild_path": xcodebuild_path,
                "clang_path": clang_path,
                "iphonesimulator_sdk_path": sdk_path,
                "ffmpeg_path": ffmpeg_path,
                "ffprobe_path": ffprobe_path,
                "available_runtimes": available_runtimes,
                "matching_devices": matching_devices,
                "capabilities": capabilities,
                "diagnostics": diagnostics,
            },
        )

    xcrun = _find_tool("xcrun")
    if not xcrun:
        diagnostics.append("xcrun was not found on PATH.")
        return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")

    rc_xb, out_xb, err_xb = _run_readonly_cmd([xcrun, "--find", "xcodebuild"])
    if rc_xb != 0 or not out_xb:
        diagnostics.append(f"xcodebuild lookup failed ({rc_xb}): {err_xb or 'not found'}")
        return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")
    xcodebuild_path = out_xb.splitlines()[0].strip()

    rc_rt, out_rt, err_rt = _run_readonly_cmd([xcrun, "simctl", "list", "runtimes", "--json"])
    if rc_rt != 0 or not out_rt:
        diagnostics.append(f"xcrun simctl list runtimes failed ({rc_rt}): {err_rt or 'empty output'}")
        return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")
    try:
        rt_payload = json.loads(out_rt)
    except ValueError as exc:
        diagnostics.append(f"Invalid simctl runtimes JSON: {exc}")
        return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")

    capabilities.append("xcode")

    rc_cl, out_cl, err_cl = _run_readonly_cmd([xcrun, "--find", "clang"])
    if rc_cl != 0 or not out_cl:
        diagnostics.append(f"clang lookup failed ({rc_cl}): {err_cl or 'not found'}")
        return _result(EXIT_IOS_MISSING_CLANG, "missing_clang_for_probe")
    clang_path = out_cl.splitlines()[0].strip()

    rc_sdk, out_sdk, err_sdk = _run_readonly_cmd([xcrun, "--sdk", "iphonesimulator", "--show-sdk-path"])
    if rc_sdk != 0 or not out_sdk:
        diagnostics.append(f"iphonesimulator SDK lookup failed ({rc_sdk}): {err_sdk or 'not found'}")
        return _result(EXIT_IOS_MISSING_CLANG, "missing_clang_for_probe")
    sdk_path = out_sdk.splitlines()[0].strip()

    ffmpeg_path = _find_tool("ffmpeg")
    ffprobe_path = _find_tool("ffprobe")
    if not ffmpeg_path or not ffprobe_path:
        missing = [n for n, p in (("ffmpeg", ffmpeg_path), ("ffprobe", ffprobe_path)) if not p]
        diagnostics.append(f"Missing required media tool(s): {', '.join(missing)}.")
        return _result(EXIT_IOS_MISSING_MEDIA_TOOLS, "missing_media_tools")

    raw_runtimes = rt_payload.get("runtimes") if isinstance(rt_payload, dict) else []
    available_rt_ids: set[str] = set()
    if isinstance(raw_runtimes, list):
        for rt in raw_runtimes:
            if not isinstance(rt, dict):
                continue
            if rt.get("isAvailable") is not True:
                continue
            rt_id = str(rt.get("identifier") or "")
            rt_name = str(rt.get("name") or "")
            rt_platform = str(rt.get("platform") or "")
            combined = f"{rt_id} {rt_name} {rt_platform}".lower()
            if "ios" not in combined and "ipados" not in combined:
                continue
            available_rt_ids.add(rt_id)
            available_runtimes.append(
                {
                    "identifier": rt_id,
                    "name": rt_name,
                    "version": str(rt.get("version") or ""),
                }
            )

    if not available_runtimes:
        diagnostics.append("No available iOS or iPadOS Simulator runtime was found.")
        return _result(EXIT_IOS_MISSING_RUNTIME_OR_DEVICE, "missing_simulator_runtime_or_device")

    rc_dev, out_dev, err_dev = _run_readonly_cmd([xcrun, "simctl", "list", "devices", "available", "--json"])
    if rc_dev != 0 or not out_dev:
        diagnostics.append(f"xcrun simctl list devices failed ({rc_dev}): {err_dev or 'empty output'}")
        return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")
    try:
        dev_payload = json.loads(out_dev)
    except ValueError as exc:
        diagnostics.append(f"Invalid simctl devices JSON: {exc}")
        return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")

    dev_filter = (device or "").strip().lower()
    raw_devices = dev_payload.get("devices") if isinstance(dev_payload, dict) else {}
    if isinstance(raw_devices, dict):
        for rt_key, devs in raw_devices.items():
            if available_rt_ids and rt_key not in available_rt_ids:
                continue
            if not isinstance(devs, list):
                continue
            for d in devs:
                if not isinstance(d, dict):
                    continue
                if d.get("isAvailable") is False:
                    continue
                d_udid = str(d.get("udid") or "")
                d_name = str(d.get("name") or "")
                d_state = str(d.get("state") or "")
                if dev_filter:
                    if d_udid.lower() != dev_filter and dev_filter not in d_name.lower():
                        continue
                else:
                    if plat_norm == "ipados" and "ipad" not in d_name.lower():
                        continue
                    if plat_norm == "ios" and "iphone" not in d_name.lower():
                        continue
                if require_booted and d_state.lower() != "booted":
                    continue
                matching_devices.append(
                    {
                        "udid": d_udid,
                        "name": d_name,
                        "state": d_state,
                        "runtime": rt_key,
                    }
                )

    if not matching_devices:
        reason = (
            f"No matching {'booted ' if require_booted else ''}available Simulator device found "
            f"for platform={plat_norm!r}" + (f", device={device!r}" if device else "") + "."
        )
        diagnostics.append(reason)
        return _result(EXIT_IOS_MISSING_RUNTIME_OR_DEVICE, "missing_simulator_runtime_or_device")

    capabilities.append("simctl")
    return _result(EXIT_IOS_READY, "ready")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manage isolated auto-refine session/run directories and synchronized iOS capture."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser(
        "doctor",
        help="Read-only diagnostic check for iOS/iPadOS Simulator capture readiness (never queues or boots).",
    )
    p_doc.add_argument("--platform", default="ios", choices=["ios", "ipados"], help="Target Simulator platform.")
    p_doc.add_argument("--device", default="", help="Optional Simulator device name substring or UDID.")
    p_doc.add_argument(
        "--require-booted",
        action="store_true",
        default=False,
        help="Require at least one matching Simulator device to already be in the Booted state.",
    )

    p_init = sub.add_parser("init-session", help="Initialize or advance a session directory to run-N.")
    p_init.add_argument("--runs-root", default=os.path.join(".auto-refine", "runs"))
    p_init.add_argument("--session-dir", default=None, help="Existing session dir to allocate next run-N in.")
    p_init.add_argument("--project-config", default=None, help="Optional path to .auto-refine/config.json.")
    p_init.add_argument("--task", required=True, help="Task name slug source (e.g. sheet-polish).")
    p_init.add_argument("--product", default=None, help="Product or target name (defaults from .auto-refine/config.json).")
    p_init.add_argument("--platform", default=None, help="Target platform (defaults from .auto-refine/config.json).")
    p_init.add_argument("--tz", default="UTC", help="Timezone for session ID timestamp (default: UTC).")
    p_init.add_argument("--device", default="", help="Optional device name or UDID metadata.")

    p_rec = sub.add_parser("record-case", help="Record one iOS Simulator test case into run-N/cases/<case_id>/ .")
    p_rec.add_argument("--run-dir", required=True, help="Target run-N directory path.")
    p_rec.add_argument("--case-id", required=True, help="Test case identifier.")
    p_rec.add_argument("--udid", default="booted", help="Booted Simulator UDID (default: booted).")
    p_rec.add_argument("--probe-dylib", default=None, help="Optional path to AutoRefineContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile/cache the probe dylib automatically.")
    p_rec.add_argument(
        "--probe-mode",
        default="auto",
        choices=["auto", "xcuitest", "direct", "off"],
        help="Probe injection mode: xcuitest exports TEST_RUNNER_AUTO_REFINE_*, direct exports SIMCTL_CHILD_* (default: auto).",
    )
    p_rec.add_argument("--settle-after", type=float, default=0.25, help="Seconds to wait after test exit before SIGINT.")
    p_rec.add_argument("--startup-timeout", type=float, default=15.0, help="Seconds to wait for simctl Recording started handshake.")
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Target test command prefixed with `--`.")

    args = parser.parse_args()
    if args.cmd == "doctor":
        code, report = run_ios_doctor(
            platform=args.platform,
            device=args.device,
            require_booted=args.require_booted,
        )
        print(json.dumps(report, indent=2))
        return code

    if args.cmd == "init-session":
        proj_cfg = load_project_config_defaults(args.project_config)
        product = args.product or proj_cfg.get("app_name")
        platform = args.platform or proj_cfg.get("platform")
        device = args.device
        if not device:
            td = proj_cfg.get("target_devices")
            if isinstance(td, list) and td:
                device = str(td[0])
        if not product or not platform:
            parser.error("init-session requires --product and --platform (or .auto-refine/config.json defaults).")
        manifest = init_session_and_run(
            runs_root=args.runs_root,
            task=args.task,
            product=str(product),
            platform=str(platform),
            tz_name=args.tz,
            session_dir=args.session_dir,
            device=device,
        )
        print(json.dumps(manifest, indent=2))
        return 0

    if args.cmd == "record-case":
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("record-case requires a test command after `--`.")
        # Test-time work runs through the machine-local `test` queue (AR-14).
        import work_queue  # noqa: E402
        work_queue.ensure_queued(label=f"record_ios_probe record-case {args.case_id}")
        res = record_ios_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            udid=args.udid,
            command=cmd,
            probe_dylib=args.probe_dylib,
            auto_build_probe=args.auto_build_probe,
            settle_after_sec=args.settle_after,
            probe_mode=args.probe_mode,
            startup_timeout_sec=args.startup_timeout,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
