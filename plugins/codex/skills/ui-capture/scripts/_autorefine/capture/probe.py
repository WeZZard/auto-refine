"""Unified native iOS and macOS probe building, doctor diagnostics, recorder setup, and synchronized capture (Layer 1)."""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

from _autorefine.capture.work_queue import host_machine_id
from _autorefine.common.primitives import (
    allocate_session_and_run,
    sha256_file as compute_file_sha256,
    sha256_file as compute_source_sha256,
    slugify,
)

# --- capture/run_layout.py ---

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
    return allocate_session_and_run(
        runs_root=runs_root,
        task=task,
        product=product,
        platform=platform,
        tz_name=tz_name,
        session_dir=session_dir,
        device=device,
    )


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


def load_or_init_manifest(run_dir: str, platform: str = "ios", udid: str = "") -> dict[str, Any]:
    """Load `run_manifest.json` from `run_dir` or construct an initial manifest object."""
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


def has_valid_probe_init(probe_log_path: str) -> bool:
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


# --- capture/ios_probe_build.py ---

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SKILL_ROOT = os.path.abspath(os.path.join(SCRIPTS_DIR, ".."))
DEFAULT_IOS_PROBE_SOURCE = os.path.join(SKILL_ROOT, "probes", "ios", "AutoRefineContinuityProbe.m")


def find_ios_probe_source(source_path: str | None = None) -> str:
    """Resolve the Objective-C probe source path from plugin or repo root."""
    if source_path:
        path = os.path.abspath(source_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Probe source not found: {path}")
        return path
    candidates = [
        DEFAULT_IOS_PROBE_SOURCE,
        os.path.join(SKILL_ROOT, "core", "probes", "ios", "AutoRefineContinuityProbe.m"),
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    raise FileNotFoundError(f"Unable to locate AutoRefineContinuityProbe.m under {SKILL_ROOT}")


def build_ios_probe(
    out_path: str | None = None,
    sdk: str = "iphonesimulator",
    arch: str = "arm64",
    deployment_target: str = "18.0",
    source_path: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Compile the iOS interval probe dylib and return build metadata."""
    src = find_ios_probe_source(source_path)
    src_hash = compute_source_sha256(src)
    cache_key = f"{sdk}:{arch}:{deployment_target}:{src_hash}"

    if out_path is None:
        default_dir = os.path.join(
            os.path.expanduser("~"),
            ".cache",
            "auto-refine",
            "ios-probe",
            f"{sdk}-{arch}",
        )
        out_path = os.path.join(default_dir, "AutoRefineContinuityProbe.dylib")
    else:
        out_path = os.path.abspath(out_path)

    stamp_path = out_path + ".sha256"
    if not force and os.path.isfile(out_path) and os.path.isfile(stamp_path):
        with open(stamp_path, "r", encoding="utf-8") as fh:
            recorded = fh.read().strip()
        if recorded == cache_key:
            return {
                "dylib_path": out_path,
                "source_path": src,
                "sdk": sdk,
                "arch": arch,
                "deployment_target": deployment_target,
                "sha256": src_hash,
                "cached": True,
            }

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    sdk_path = subprocess.check_output(["xcrun", "--sdk", sdk, "--show-sdk-path"], text=True).strip()

    min_flag = (
        f"-mios-simulator-version-min={deployment_target}"
        if sdk == "iphonesimulator"
        else f"-miphoneos-version-min={deployment_target}"
    )

    cmd = [
        "xcrun",
        "clang",
        "-fobjc-arc",
        "-dynamiclib",
        "-Os",
        "-arch",
        arch,
        "-isysroot",
        sdk_path,
        min_flag,
        "-framework",
        "Foundation",
        "-framework",
        "UIKit",
        "-framework",
        "QuartzCore",
        "-framework",
        "CoreGraphics",
        src,
        "-o",
        out_path,
    ]
    subprocess.check_call(cmd)
    subprocess.check_call(["codesign", "--force", "--sign", "-", "--timestamp=none", out_path])

    with open(stamp_path, "w", encoding="utf-8") as fh:
        fh.write(cache_key + "\n")

    return {
        "dylib_path": out_path,
        "source_path": src,
        "sdk": sdk,
        "arch": arch,
        "deployment_target": deployment_target,
        "sha256": src_hash,
        "cached": False,
    }


# --- capture/ios_doctor.py ---

EXIT_IOS_READY = 0
EXIT_IOS_MISSING_XCODE = 11
EXIT_IOS_MISSING_MEDIA_TOOLS = 12
EXIT_IOS_MISSING_RUNTIME_OR_DEVICE = 16
EXIT_IOS_MISSING_CLANG = 17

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
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, check=True
            ).stdout
        if (
            target_udid.lower() != "booted"
            and "SIMULATOR_DEVICE_SET" not in os.environ
            and not os.path.isdir(os.path.expanduser(f"~/Library/Developer/CoreSimulator/Devices/{target_udid}"))
        ):
            raise FileNotFoundError(target_udid)
        return _STDLIB_SUBPROCESS_RUN(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, check=True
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
    form_factor = "phone" if min_mm < 110.0 else ("tablet" if min_mm < 240.0 else "desktop")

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
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False)
        return (res.returncode, res.stdout.strip(), res.stderr.strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (127, "", str(exc))


def run_ios_doctor(
    platform: str = "ios",
    device: str = "",
    require_booted: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Strictly read-only diagnostic check for iOS/iPadOS Simulator capture readiness."""
    plat_norm = (platform or "ios").strip().lower()
    if plat_norm not in ("ios", "ipados"):
        plat_norm = "ipados" if "ipad" in plat_norm else "ios"

    host_id = host_machine_id()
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
            if not isinstance(rt, dict) or rt.get("isAvailable") is not True:
                continue
            rt_id = str(rt.get("identifier") or "")
            rt_name = str(rt.get("name") or "")
            rt_platform = str(rt.get("platform") or "")
            combined = f"{rt_id} {rt_name} {rt_platform}".lower()
            if "ios" not in combined and "ipados" not in combined:
                continue
            available_rt_ids.add(rt_id)
            available_runtimes.append(
                {"identifier": rt_id, "name": rt_name, "version": str(rt.get("version") or "")}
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
                if not isinstance(d, dict) or d.get("isAvailable") is False:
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
                matching_devices.append({"udid": d_udid, "name": d_name, "state": d_state, "runtime": rt_key})

    if not matching_devices:
        reason = (
            f"No matching {'booted ' if require_booted else ''}available Simulator device found "
            f"for platform={plat_norm!r}" + (f", device={device!r}" if device else "") + "."
        )
        diagnostics.append(reason)
        return _result(EXIT_IOS_MISSING_RUNTIME_OR_DEVICE, "missing_simulator_runtime_or_device")

    capabilities.append("simctl")
    return _result(EXIT_IOS_READY, "ready")


# --- capture/ios_recorder.py ---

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


# --- capture/macos_signature.py ---

NATIVE_RECORDER_BACKEND = "native-sck"
DEFAULT_RECORDER_APP_PATH = os.path.join(
    "~",
    "Library",
    "Application Support",
    "AutoRefine",
    "AutoRefineMacRecorder.app",
)
LEGACY_APPLICATIONS_APP_PATH = "/Applications/AutoRefineMacRecorder.app"
DEFAULT_RECORDER_BUNDLE_ID = "com.wezzard-design.auto-refine.mac.recorder"
RECORDER_APP_ENV = "AUTO_REFINE_MAC_RECORDER_APP"
RECORDER_BUNDLE_ID_ENV = "AUTO_REFINE_MAC_RECORDER_BUNDLE_ID"

DEFAULT_RELEASE_ARCHIVE_URL = (
    "https://github.com/WeZZard/auto-refine/releases/latest/download/AutoRefineMacRecorder-macos-arm64.zip"
)
DEFAULT_RELEASE_SHA256SUMS_URL = "https://github.com/WeZZard/auto-refine/releases/latest/download/SHA256SUMS"
DEFAULT_RELEASE_API_URL = "https://api.github.com/repos/WeZZard/auto-refine/releases/latest"
RELEASE_URL_ENV = "AUTO_REFINE_MAC_RECORDER_URL"
RELEASE_SHA256SUMS_URL_ENV = "AUTO_REFINE_MAC_RECORDER_SHA256SUMS_URL"
RELEASE_API_URL_ENV = "AUTO_REFINE_MAC_RECORDER_RELEASE_API_URL"

EXIT_READY = 0
EXIT_TARGET_UNREACHABLE = 10
EXIT_RECORDER_MISSING = 11
EXIT_SIGNATURE_OR_QUARANTINE = 12
EXIT_DUPLICATE_LEGACY_APP = 13
EXIT_DESKTOP_SESSION_LOCKED = 14
EXIT_PERMISSION_OR_CONSENT = 15
EXIT_MULTIMEDIA_TOOLS_MISSING = 16
EXIT_PROBE_COMPAT = 17

VM_IMAGE_CAPTURE_BEHAVIOR_NOTICE = (
    "Virtualization UX trap — two approvals & 30-day frozen VM timestamp: "
    "(1) Toggling AutoRefineMacRecorder ON in System Settings > Privacy & Security > Screen & System Audio Recording only completes step 1 of 2; "
    'macOS 15+ does not show its second confirmation dialog ("AutoRefineMacRecorder is requesting to bypass the system private window picker '
    'and directly access your screen and audio") until an actual screen capture runs. Sealing or snapshotting a VM right after toggling '
    "System Settings leaves that second prompt unapproved and blocks clones on first capture—always run `record_macos_probe.py doctor`, "
    "click Allow on the popup, and re-run `doctor` until it exits 0 before shutting down and saving the VM image. "
    "(2) On a daily-use personal Mac, routine captures keep advancing macOS's last-used timestamp so users rarely see the 30-day (2592000 seconds) "
    "inactivity reminder again. Saving a VM base image or snapshot freezes that timestamp on disk, so clones booted more than 30 days after the base image "
    "was saved appear idle for >30 days to macOS and re-display the confirmation dialog unless you boot the writable base image in GUI to click Allow "
    "and re-save it cleanly, or enroll the VM fleet in MDM with Apple's com.apple.applicationaccess `forceBypassScreenCaptureAlert` restriction enabled."
)

_SEMVER_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


def resolve_expected_recorder_app_path(recorder_app: str | None = None) -> str:
    """Resolve the configured `AutoRefineMacRecorder.app` path without requiring it on disk."""
    raw = (recorder_app or "").strip() or os.environ.get(RECORDER_APP_ENV, "").strip() or DEFAULT_RECORDER_APP_PATH
    return os.path.abspath(os.path.expanduser(raw))


def resolve_expected_recorder_bundle_id(bundle_id: str | None = None) -> str:
    """Resolve expected CFBundleIdentifier for `AutoRefineMacRecorder.app`."""
    return (bundle_id or "").strip() or os.environ.get(RECORDER_BUNDLE_ID_ENV, "").strip() or DEFAULT_RECORDER_BUNDLE_ID


def resolve_recorder_app_path(recorder_app: str | None = None) -> str:
    """Resolve and validate the installed signed `AutoRefineMacRecorder.app` path."""
    app_path = resolve_expected_recorder_app_path(recorder_app)
    exec_path = os.path.join(app_path, "Contents", "MacOS", "AutoRefineMacRecorder")
    if not os.path.isdir(app_path) or not os.path.isfile(exec_path):
        raise RuntimeError(
            f"Signed macOS recorder app bundle not found at '{app_path}'. "
            "Install via `record_macos_probe.py install-recorder` or build with "
            "`build_macos_probe.py --target recorder` using an Apple Developer signing identity."
        )
    return app_path


def read_bundle_id_from_app(app_path: str) -> str | None:
    plist_path = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.isfile(plist_path):
        return None
    try:
        with open(plist_path, "rb") as pfh:
            plist_data = plistlib.load(pfh)
        return str(plist_data.get("CFBundleIdentifier") or "").strip() or None
    except Exception:
        return None


def parse_sha256sums_entry(text: str, filename: str) -> str:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2 and os.path.basename(parts[-1].lstrip("*")) == filename:
            return parts[0].lower()
    raise RuntimeError(f"Checksum entry for '{filename}' not found in SHA256SUMS")


def verify_recorder_app_signature(
    app_path: str,
    bundle_id: str | None = None,
    require_release: bool = False,
) -> dict[str, Any]:
    """Validate quarantine status, code signature, no-cdhash requirement, and optional notarization/Gatekeeper."""
    resolved_app = os.path.abspath(os.path.expanduser(app_path))
    expected_bundle_id = resolve_expected_recorder_bundle_id(bundle_id)
    actual_bundle_id = read_bundle_id_from_app(resolved_app)
    eff_bundle = actual_bundle_id or expected_bundle_id

    def _fail(reason: str, *, has_quarantine: bool = False, dr: str | None = None) -> dict[str, Any]:
        return {
            "valid": False,
            "bundle_id": eff_bundle,
            "expected_bundle_id": expected_bundle_id,
            "has_quarantine": has_quarantine,
            "require_release": require_release,
            "designated_requirement": dr,
            "reason": reason,
        }

    if actual_bundle_id and actual_bundle_id != expected_bundle_id:
        return _fail(f"Unexpected CFBundleIdentifier '{actual_bundle_id}' (expected '{expected_bundle_id}')")

    xattr_res = subprocess.run(
        ["xattr", "-p", "com.apple.quarantine", resolved_app], capture_output=True, text=True, check=False
    )
    if xattr_res.returncode == 0:
        return _fail(f"App carries com.apple.quarantine attribute ({xattr_res.stdout.strip()!r})", has_quarantine=True)

    verify_res = subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", resolved_app], capture_output=True, text=True, check=False
    )
    if verify_res.returncode != 0:
        return _fail(f"codesign --verify failed: {(verify_res.stderr or verify_res.stdout).strip()}")

    dr_res = subprocess.run(["codesign", "-dr", "-", resolved_app], capture_output=True, text=True, check=False)
    dr_out = "\n".join(part for part in (dr_res.stdout, dr_res.stderr) if part).strip()
    if dr_res.returncode != 0:
        return _fail(f"codesign -dr - failed: {dr_out}", dr=dr_out or None)
    if "cdhash" in dr_out.lower():
        return _fail("Designated Requirement contains cdhash (breaks TCC persistence across rebuilds)", dr=dr_out)

    expected_ident = f'identifier "{expected_bundle_id}"'
    if expected_ident not in dr_out or not any(
        marker in dr_out for marker in ("anchor apple", "subject.OU", "certificate")
    ):
        return _fail(f"Designated Requirement missing expected {expected_ident} or Apple certificate anchor", dr=dr_out)

    if require_release:
        staple_res = subprocess.run(
            ["xcrun", "stapler", "validate", resolved_app], capture_output=True, text=True, check=False
        )
        if staple_res.returncode != 0:
            return _fail(f"stapler validate failed: {(staple_res.stderr or staple_res.stdout).strip()}", dr=dr_out)
        spctl_res = subprocess.run(["spctl", "-a", "-vv", resolved_app], capture_output=True, text=True, check=False)
        if spctl_res.returncode != 0:
            return _fail(f"spctl Gatekeeper check failed: {(spctl_res.stderr or spctl_res.stdout).strip()}", dr=dr_out)

    return {
        "valid": True,
        "bundle_id": eff_bundle,
        "expected_bundle_id": expected_bundle_id,
        "has_quarantine": False,
        "require_release": require_release,
        "designated_requirement": dr_out,
        "reason": None,
    }


def _read_version_from_app(app_path: str) -> tuple[str | None, str | None]:
    plist_path = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.isfile(plist_path):
        return None, None
    try:
        with open(plist_path, "rb") as pfh:
            plist_data = plistlib.load(pfh)
        short_ver = str(plist_data.get("CFBundleShortVersionString") or "").strip() or None
        bundle_ver = str(plist_data.get("CFBundleVersion") or "").strip() or None
        return short_ver, bundle_ver
    except Exception:
        return None, None


def _parse_semver(raw: str | None) -> tuple[tuple[int, ...], int, str] | None:
    if not raw:
        return None
    m = _SEMVER_RE.match(raw.strip())
    if not m:
        return None
    nums = [int(p) for p in m.group(1).split(".")]
    while len(nums) < 3:
        nums.append(0)
    pre = m.group(2)
    return (tuple(nums), 1 if pre is None else 0, pre or "")


def check_recorder_update(
    app_path: str | None = None,
    release_api_url: str | None = None,
    timeout_sec: float = 3.0,
    opener: Any = None,
) -> dict[str, Any]:
    """Non-blocking check comparing installed recorder version against latest GitHub Release."""
    resolved_app = resolve_expected_recorder_app_path(app_path)
    exec_path = os.path.join(resolved_app, "Contents", "MacOS", "AutoRefineMacRecorder")
    installed = os.path.isdir(resolved_app) and os.path.isfile(exec_path)
    short_ver, bundle_ver = _read_version_from_app(resolved_app)
    installed_version = short_ver or bundle_ver
    api_url = (
        (release_api_url or "").strip() or os.environ.get(RELEASE_API_URL_ENV, "").strip() or DEFAULT_RELEASE_API_URL
    )
    bounded_timeout = max(0.1, float(timeout_sec))

    try:
        if opener is not None:
            resp = opener(api_url, timeout=bounded_timeout)
        else:
            req = urllib.request.Request(
                api_url,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "auto-refine"},
            )
            resp = urllib.request.urlopen(req, timeout=bounded_timeout)
        with resp:
            raw_bytes = resp.read()
        payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        if not isinstance(payload, dict):
            raise ValueError("Unexpected release API payload type")
        tag_name = str(payload.get("tag_name") or payload.get("version") or payload.get("name") or "").strip() or None
        latest_parsed = _parse_semver(tag_name)
        if latest_parsed is None:
            raise ValueError(f"Unable to parse release version from tag {tag_name!r}")
        latest_version = ".".join(str(x) for x in latest_parsed[0])
        if latest_parsed[2]:
            latest_version = f"{latest_version}-{latest_parsed[2]}"
        installed_parsed = _parse_semver(short_ver) or _parse_semver(bundle_ver)
        return {
            "checked": True,
            "update_available": bool(installed_parsed is not None and latest_parsed > installed_parsed),
            "installed": installed,
            "installed_version": installed_version,
            "bundle_version": bundle_ver,
            "latest_version": latest_version,
            "tag_name": tag_name,
            "release_url": payload.get("html_url"),
            "error": None,
        }
    except Exception as exc:
        return {
            "checked": False,
            "update_available": False,
            "installed": installed,
            "installed_version": installed_version,
            "bundle_version": bundle_ver,
            "latest_version": None,
            "tag_name": None,
            "release_url": None,
            "error": f"{type(exc).__name__}: {exc}",
        }


# --- capture/macos_env.py ---

LOCAL_ENV_CONFIG_PATH = os.path.join("~", ".config", "auto-refine", "macos-env.json")
LOCAL_ENV_CONFIG_ENV = "AUTO_REFINE_LOCAL_CONFIG"


def resolve_local_env_config_path(config_path: str | None = None) -> str:
    """Resolve per-machine environment config path outside shared repository configs."""
    raw = (config_path or "").strip() or os.environ.get(LOCAL_ENV_CONFIG_ENV, "").strip() or LOCAL_ENV_CONFIG_PATH
    return os.path.abspath(os.path.expanduser(raw))


def load_local_env_config(config_path: str | None = None) -> dict[str, Any]:
    """Load machine-local macOS execution topology preferences."""
    path = resolve_local_env_config_path(config_path)
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _build_target_key(
    mode: str,
    vm_provider: str | None = None,
    vm_target: str | None = None,
    os_version: str | None = None,
) -> str:
    return f"{mode}:{vm_provider or ''}:{vm_target or ''}:{os_version or ''}"


def save_local_env_config(
    mode: str | None = None,
    vm_provider: str | None = None,
    vm_target: str | None = None,
    environment_fingerprint: str | None = None,
    config_path: str | None = None,
    os_version: str | None = None,
    decline_vm: bool = False,
    clear_vm_decline: bool = False,
    last_doctor_status: str | None = None,
) -> dict[str, Any]:
    """Persist machine-local macOS execution topology preferences outside the project repo."""
    if decline_vm and clear_vm_decline:
        raise ValueError("Cannot specify both decline_vm and clear_vm_decline.")

    path = resolve_local_env_config_path(config_path)
    existing = load_local_env_config(path)

    if mode is not None:
        if mode not in ("local", "isolated-vm", "physical-mac"):
            raise ValueError(f"Unsupported macOS execution mode: {mode!r}")
        resolved_mode = mode
        resolved_provider = vm_provider
        resolved_target = vm_target
        resolved_os_version = (os_version.strip() or None) if isinstance(os_version, str) else os_version
    else:
        has_mutation = any(
            (
                decline_vm,
                clear_vm_decline,
                os_version is not None,
                vm_provider is not None,
                vm_target is not None,
                environment_fingerprint is not None,
                last_doctor_status is not None,
            )
        )
        if not has_mutation:
            raise ValueError(f"Unsupported macOS execution mode: {mode!r}")
        raw_existing_mode = existing.get("macos_execution_mode")
        resolved_mode = raw_existing_mode if raw_existing_mode in ("local", "isolated-vm", "physical-mac") else "local"
        resolved_provider = vm_provider if vm_provider is not None else existing.get("vm_provider")
        resolved_target = vm_target if vm_target is not None else existing.get("vm_target")
        resolved_os_version = (
            ((os_version.strip() or None) if isinstance(os_version, str) else os_version)
            if os_version is not None
            else existing.get("os_version")
        )

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    target_key = _build_target_key(resolved_mode, resolved_provider, resolved_target, resolved_os_version)
    resolved_fp = (
        environment_fingerprint
        or (
            existing.get("environment_fingerprint")
            if mode is None and os_version is None and vm_provider is None and vm_target is None
            else None
        )
        or target_key
    )

    existing_targets = existing.get("targets")
    targets: dict[str, Any] = dict(existing_targets) if isinstance(existing_targets, dict) else {}
    prev_target = targets.get(target_key) if isinstance(targets.get(target_key), dict) else {}
    resolved_doctor_status = (
        last_doctor_status if last_doctor_status is not None else prev_target.get("last_doctor_status")
    )

    targets[target_key] = {
        "macos_execution_mode": resolved_mode,
        "vm_provider": resolved_provider,
        "vm_target": resolved_target,
        "os_version": resolved_os_version,
        "environment_fingerprint": resolved_fp,
        "last_doctor_status": resolved_doctor_status,
        "updated_at_utc": now_utc,
    }

    payload: dict[str, Any] = dict(existing)
    payload.pop("provider_scope", None)
    payload.pop("migration_recheck_required", None)
    payload.update(
        {
            "macos_execution_mode": resolved_mode,
            "vm_provider": resolved_provider,
            "vm_target": resolved_target,
            "os_version": resolved_os_version,
            "environment_fingerprint": resolved_fp,
            "last_doctor_status": resolved_doctor_status,
            "updated_at_utc": now_utc,
            "targets": targets,
        }
    )

    if decline_vm:
        payload["declined_vm_recommendation"] = True
        payload["declined_vm_at_utc"] = now_utc
    elif clear_vm_decline:
        payload["declined_vm_recommendation"] = False
        payload.pop("declined_vm_at_utc", None)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    return {"config_path": path, **payload}


# --- capture/macos_probe_build.py ---

DEFAULT_MACOS_PROBE_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacContinuityProbe.m")
DEFAULT_RECORDER_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacRecorder.m")

SIGN_IDENTITY_ENV = "AUTO_REFINE_MAC_SIGN_IDENTITY"
NOTARY_PROFILE_ENV = "AUTO_REFINE_MAC_NOTARY_PROFILE"
NOTARY_KEYCHAIN_ENV = "AUTO_REFINE_MAC_NOTARY_KEYCHAIN"


def find_macos_probe_source(source_path: str | None = None) -> str:
    """Resolve the Objective-C macOS probe source path from plugin or repo root."""
    if source_path:
        path = os.path.abspath(source_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"macOS probe source not found: {path}")
        return path
    for cand in (DEFAULT_MACOS_PROBE_SOURCE, os.path.join(SKILL_ROOT, "core", "probes", "macos", "AutoRefineMacContinuityProbe.m")):
        if os.path.isfile(cand):
            return cand
    raise FileNotFoundError(f"Unable to locate AutoRefineMacContinuityProbe.m under {SKILL_ROOT}")


def find_recorder_source(source_path: str | None = None) -> str:
    """Resolve the Objective-C native macOS ScreenCaptureKit recorder source path."""
    if source_path:
        path = os.path.abspath(source_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"macOS recorder source not found: {path}")
        return path
    for cand in (
        DEFAULT_RECORDER_SOURCE,
        os.path.join(SKILL_ROOT, "core", "probes", "macos", "AutoRefineMacRecorder.m"),
    ):
        if os.path.isfile(cand):
            return cand
    raise FileNotFoundError(f"Unable to locate AutoRefineMacRecorder.m under {SKILL_ROOT}")


def build_macos_probe(
    out_path: str | None = None,
    sdk: str = "macosx",
    arch: str = "arm64",
    deployment_target: str = "15.0",
    source_path: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Compile the macOS interval probe dylib and return build metadata."""
    src = find_macos_probe_source(source_path)
    src_hash = compute_source_sha256(src)
    cache_key = f"{sdk}:{arch}:{deployment_target}:{src_hash}"

    if out_path is None:
        default_dir = os.path.join(os.path.expanduser("~"), ".cache", "auto-refine", "macos-probe", f"{sdk}-{arch}")
        out_path = os.path.join(default_dir, "AutoRefineMacContinuityProbe.dylib")
    else:
        out_path = os.path.abspath(out_path)

    stamp_path = out_path + ".sha256"
    if not force and os.path.isfile(out_path) and os.path.isfile(stamp_path):
        with open(stamp_path, "r", encoding="utf-8") as fh:
            if fh.read().strip() == cache_key:
                return {
                    "dylib_path": out_path,
                    "source_path": src,
                    "sdk": sdk,
                    "arch": arch,
                    "deployment_target": deployment_target,
                    "sha256": src_hash,
                    "cached": True,
                }

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    sdk_path = subprocess.check_output(["xcrun", "--sdk", sdk, "--show-sdk-path"], text=True).strip()

    subprocess.check_call(
        [
            "xcrun",
            "clang",
            "-fobjc-arc",
            "-dynamiclib",
            "-Os",
            "-arch",
            arch,
            "-isysroot",
            sdk_path,
            f"-mmacosx-version-min={deployment_target}",
            "-framework",
            "Foundation",
            "-framework",
            "AppKit",
            "-framework",
            "QuartzCore",
            "-framework",
            "CoreGraphics",
            src,
            "-o",
            out_path,
        ]
    )
    subprocess.check_call(["codesign", "--force", "--sign", "-", "--timestamp=none", out_path])

    with open(stamp_path, "w", encoding="utf-8") as fh:
        fh.write(cache_key + "\n")

    return {
        "dylib_path": out_path,
        "source_path": src,
        "sdk": sdk,
        "arch": arch,
        "deployment_target": deployment_target,
        "sha256": src_hash,
        "cached": False,
    }




def resolve_recorder_bundle_id(bundle_id: str | None = None) -> str:
    raw = (bundle_id or "").strip() or os.environ.get(RECORDER_BUNDLE_ID_ENV, "").strip() or DEFAULT_RECORDER_BUNDLE_ID
    if not raw or any(ch.isspace() for ch in raw):
        raise ValueError(f"Invalid macOS recorder bundle identifier: {raw!r}")
    return raw


def resolve_sign_identity(sign_identity: str | None = None) -> str:
    raw = (sign_identity if sign_identity is not None else os.environ.get(SIGN_IDENTITY_ENV, "")).strip()
    if not raw or raw == "-":
        raise ValueError(
            f"A valid Apple Developer signing identity is required via --sign-identity or {SIGN_IDENTITY_ENV}; "
            "ad-hoc signing ('-') and empty identities are prohibited for both debug and release builds."
        )
    return raw


def resolve_notary_profile(notary_profile: str | None = None) -> str | None:
    raw = (notary_profile if notary_profile is not None else os.environ.get(NOTARY_PROFILE_ENV, "")).strip()
    return raw or None


def resolve_notary_keychain(notary_keychain: str | None = None) -> str | None:
    raw = (notary_keychain if notary_keychain is not None else os.environ.get(NOTARY_KEYCHAIN_ENV, "")).strip()
    return os.path.abspath(os.path.expanduser(raw)) if raw else None


def _recorder_stamp_path(app_path: str) -> str:
    digest = hashlib.sha256(os.path.abspath(app_path).encode("utf-8")).hexdigest()[:16]
    return os.path.join(os.path.expanduser("~"), ".cache", "auto-refine", "macos-recorder", f"stamp-{digest}.json")


def _build_recorder_info_plist(bundle_id: str, deployment_target: str, bundle_version: str = "1") -> bytes:
    payload = {
        "CFBundleIdentifier": bundle_id,
        "CFBundleName": "AutoRefineMacRecorder",
        "CFBundleDisplayName": "AutoRefineMacRecorder",
        "CFBundleExecutable": "AutoRefineMacRecorder",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": str(bundle_version),
        "CFBundleShortVersionString": "1.0.0",
        "LSMinimumSystemVersion": deployment_target,
        "LSUIElement": True,
        "NSScreenCaptureUsageDescription": (
            "AutoRefineMacRecorder captures screen video during automated visual UI verification runs."
        ),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def verify_signed_app(app_path: str, bundle_id: str) -> str:
    subprocess.check_call(["codesign", "--verify", "--deep", "--strict", app_path])
    req_out = subprocess.check_output(["codesign", "-dr", "-", app_path], stderr=subprocess.STDOUT, text=True)
    if "cdhash" in req_out.lower():
        raise RuntimeError(
            f"Code signing designated requirement contains cdhash (which breaks TCC persistence): {req_out.strip()!r}"
        )
    expected_ident = f'identifier "{bundle_id}"'
    if expected_ident not in req_out:
        raise RuntimeError(f"Code signing designated requirement missing {expected_ident!r}: {req_out.strip()!r}")
    if not any(marker in req_out for marker in ("anchor apple", "subject.OU", "certificate")):
        raise RuntimeError(
            f"Code signing designated requirement lacks an Apple developer certificate anchor: {req_out.strip()!r}"
        )
    return req_out.strip()


def _notarize_and_staple_app(app_path: str, notary_profile: str, notary_keychain: str | None = None) -> None:
    with tempfile.TemporaryDirectory() as tmp_dir:
        zip_path = os.path.join(tmp_dir, "AutoRefineMacRecorder.zip")
        subprocess.check_call(["ditto", "-c", "-k", "--keepParent", app_path, zip_path])
        submit_cmd = ["xcrun", "notarytool", "submit", zip_path, "--keychain-profile", notary_profile]
        if notary_keychain:
            submit_cmd.extend(["--keychain", notary_keychain])
        submit_cmd.append("--wait")
        subprocess.check_call(submit_cmd)
        subprocess.check_call(["xcrun", "stapler", "staple", app_path])
        subprocess.check_call(["xcrun", "stapler", "validate", app_path])


def install_bundle_atomically(staged_app: str, dest_app: str) -> None:
    parent_dir = os.path.dirname(dest_app)
    os.makedirs(parent_dir, exist_ok=True)
    pid = os.getpid()
    staging_copy = os.path.join(parent_dir, f".AutoRefineMacRecorder.staging.{pid}.app")
    backup_copy = os.path.join(parent_dir, f".AutoRefineMacRecorder.backup.{pid}.app")
    for path in (staging_copy, backup_copy):
        if os.path.lexists(path):
            shutil.rmtree(path)
    shutil.copytree(staged_app, staging_copy, symlinks=True)
    had_existing = os.path.lexists(dest_app)
    try:
        if had_existing:
            os.rename(dest_app, backup_copy)
        os.rename(staging_copy, dest_app)
    except Exception:
        if had_existing and os.path.lexists(backup_copy) and not os.path.lexists(dest_app):
            os.rename(backup_copy, dest_app)
        if os.path.lexists(staging_copy):
            shutil.rmtree(staging_copy, ignore_errors=True)
        raise
    if os.path.lexists(backup_copy):
        shutil.rmtree(backup_copy, ignore_errors=True)


def build_macos_recorder_app(
    app_path: str | None = None,
    sign_identity: str | None = None,
    bundle_id: str | None = None,
    notary_profile: str | None = None,
    notary_keychain: str | None = None,
    sdk: str = "macosx",
    arch: str = "arm64",
    deployment_target: str = "15.0",
    source_path: str | None = None,
    bundle_version: str = "1",
    force: bool = False,
) -> dict[str, Any]:
    """Compile, sign, optionally notarize, and install `AutoRefineMacRecorder.app`."""
    identity = resolve_sign_identity(sign_identity)
    resolved_app = resolve_expected_recorder_app_path(app_path)
    resolved_bundle_id = resolve_recorder_bundle_id(bundle_id)
    resolved_notary = resolve_notary_profile(notary_profile)
    resolved_notary_keychain = resolve_notary_keychain(notary_keychain)

    src = find_recorder_source(source_path)
    src_hash = compute_source_sha256(src)
    plist_bytes = _build_recorder_info_plist(resolved_bundle_id, deployment_target, bundle_version)
    cache_key = json.dumps(
        {
            "sdk": sdk,
            "arch": arch,
            "deployment_target": deployment_target,
            "bundle_id": resolved_bundle_id,
            "bundle_version": str(bundle_version),
            "sign_identity": identity,
            "notary_profile": resolved_notary or "",
            "src_hash": src_hash,
            "plist_hash": hashlib.sha256(plist_bytes).hexdigest(),
        },
        sort_keys=True,
    )

    dest_exec = os.path.join(resolved_app, "Contents", "MacOS", "AutoRefineMacRecorder")
    stamp_path = _recorder_stamp_path(resolved_app)

    if not force and os.path.isdir(resolved_app) and os.path.isfile(dest_exec) and os.path.isfile(stamp_path):
        try:
            with open(stamp_path, "r", encoding="utf-8") as fh:
                recorded = json.load(fh)
            if recorded.get("cache_key") == cache_key:
                designated_req = verify_signed_app(resolved_app, resolved_bundle_id)
                return {
                    "app_path": resolved_app,
                    "executable_path": dest_exec,
                    "bundle_id": resolved_bundle_id,
                    "sign_identity": identity,
                    "designated_requirement": designated_req,
                    "notarized": bool(resolved_notary),
                    "source_path": src,
                    "sdk": sdk,
                    "arch": arch,
                    "deployment_target": deployment_target,
                    "sha256": src_hash,
                    "cached": True,
                }
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
            pass

    sdk_path = subprocess.check_output(["xcrun", "--sdk", sdk, "--show-sdk-path"], text=True).strip()

    with tempfile.TemporaryDirectory() as stage_dir:
        staged_app = os.path.join(stage_dir, os.path.basename(resolved_app))
        staged_contents = os.path.join(staged_app, "Contents")
        staged_macos = os.path.join(staged_contents, "MacOS")
        os.makedirs(staged_macos, exist_ok=True)
        with open(os.path.join(staged_contents, "Info.plist"), "wb") as pfh:
            pfh.write(plist_bytes)

        staged_exec = os.path.join(staged_macos, "AutoRefineMacRecorder")
        subprocess.check_call(
            [
                "xcrun",
                "clang",
                "-fobjc-arc",
                "-Wno-deprecated-declarations",
                "-Os",
                "-arch",
                arch,
                "-isysroot",
                sdk_path,
                f"-mmacosx-version-min={deployment_target}",
                "-framework",
                "Foundation",
                "-framework",
                "AppKit",
                "-framework",
                "ScreenCaptureKit",
                "-framework",
                "AVFoundation",
                "-framework",
                "CoreMedia",
                "-framework",
                "CoreVideo",
                "-framework",
                "CoreGraphics",
                "-framework",
                "QuartzCore",
                src,
                "-o",
                staged_exec,
            ]
        )
        subprocess.check_call(
            [
                "codesign",
                "--force",
                "--sign",
                identity,
                "--options",
                "runtime",
                "--timestamp",
                "--identifier",
                resolved_bundle_id,
                staged_app,
            ]
        )
        designated_req = verify_signed_app(staged_app, resolved_bundle_id)
        if resolved_notary:
            _notarize_and_staple_app(staged_app, resolved_notary, resolved_notary_keychain)
            designated_req = verify_signed_app(staged_app, resolved_bundle_id)
        install_bundle_atomically(staged_app, resolved_app)

    os.makedirs(os.path.dirname(stamp_path), exist_ok=True)
    with open(stamp_path, "w", encoding="utf-8") as fh:
        json.dump({"cache_key": cache_key, "app_path": resolved_app}, fh, indent=2)
        fh.write("\n")

    return {
        "app_path": resolved_app,
        "executable_path": dest_exec,
        "bundle_id": resolved_bundle_id,
        "sign_identity": identity,
        "designated_requirement": designated_req,
        "notarized": bool(resolved_notary),
        "source_path": src,
        "sdk": sdk,
        "arch": arch,
        "deployment_target": deployment_target,
        "sha256": src_hash,
        "cached": False,
    }


def package_recorder_release(app_path: str, out_dir: str, arch: str = "arm64") -> dict[str, Any]:
    """Package a verified signed `.app` bundle into a release zip and `SHA256SUMS`."""
    resolved_app = os.path.abspath(os.path.expanduser(app_path))
    plist_path = os.path.join(resolved_app, "Contents", "Info.plist")
    if not os.path.isfile(plist_path):
        raise FileNotFoundError(f"Recorder Info.plist not found at {plist_path}")
    with open(plist_path, "rb") as pfh:
        plist_data = plistlib.load(pfh)
    bundle_id = str(plist_data.get("CFBundleIdentifier") or "").strip()
    if not bundle_id:
        raise ValueError(f"Missing CFBundleIdentifier in {plist_path}")

    verify_signed_app(resolved_app, bundle_id)

    resolved_out = os.path.abspath(os.path.expanduser(out_dir))
    os.makedirs(resolved_out, exist_ok=True)
    archive_name = f"AutoRefineMacRecorder-macos-{arch}.zip"
    archive_path = os.path.join(resolved_out, archive_name)
    if os.path.lexists(archive_path):
        os.remove(archive_path)
    subprocess.check_call(["ditto", "-c", "-k", "--keepParent", resolved_app, archive_path])
    digest = compute_source_sha256(archive_path)
    sums_path = os.path.join(resolved_out, "SHA256SUMS")
    with open(sums_path, "w", encoding="utf-8") as sfh:
        sfh.write(f"{digest}  {archive_name}\n")
    return {"release_archive": archive_path, "release_sha256": digest, "sha256sums_path": sums_path}


# --- capture/macos_installer.py ---

def _locate_extracted_app(root_dir: str) -> str:
    direct = os.path.join(root_dir, "AutoRefineMacRecorder.app")
    if os.path.isdir(direct):
        return direct
    for dirpath, dirnames, _ in os.walk(root_dir):
        for d in sorted(dirnames):
            if d.endswith(".app"):
                cand = os.path.join(dirpath, d)
                if os.path.isfile(os.path.join(cand, "Contents", "MacOS", "AutoRefineMacRecorder")):
                    return cand
    raise FileNotFoundError(f"AutoRefineMacRecorder.app not found in extracted archive under {root_dir}")


def install_recorder_app(
    app_path: str | None = None,
    from_archive: str | None = None,
    from_app: str | None = None,
    release_url: str | None = None,
    sha256: str | None = None,
    sha256_url: str | None = None,
    allow_dev_signed: bool = False,
    remove_legacy_applications: bool = False,
) -> dict[str, Any]:
    """Download/import, clear quarantine unconditionally, verify signature, and atomically install `.app`."""
    dest_app = resolve_expected_recorder_app_path(app_path)
    if sum(bool(x) for x in (from_archive, from_app, release_url)) > 1:
        raise ValueError("Specify at most one of from_archive, from_app, or release_url.")

    require_release = not allow_dev_signed

    with tempfile.TemporaryDirectory() as work_dir:
        staged_dir = os.path.join(work_dir, "staged")
        os.makedirs(staged_dir, exist_ok=True)
        verified_sha256: str | None = None

        if from_app:
            source_kind = "local_app"
            src_app = os.path.abspath(os.path.expanduser(from_app))
            if not os.path.isdir(src_app):
                raise FileNotFoundError(f"Source app bundle not found: {src_app}")
            staged_app = os.path.join(staged_dir, os.path.basename(dest_app))
            shutil.copytree(src_app, staged_app, symlinks=True)
        else:
            if from_archive:
                source_kind = "local_archive"
                archive_path = os.path.abspath(os.path.expanduser(from_archive))
                if not os.path.isfile(archive_path):
                    raise FileNotFoundError(f"Recorder archive not found: {archive_path}")
                actual_hash = compute_file_sha256(archive_path).lower()
                if sha256:
                    expected_hash = sha256.strip().lower()
                    if actual_hash != expected_hash:
                        raise RuntimeError(
                            f"SHA-256 mismatch for '{archive_path}': got {actual_hash}, expected {expected_hash}"
                        )
                verified_sha256 = actual_hash
            else:
                source_kind = "release_download"
                dl_url = (
                    (release_url or "").strip()
                    or os.environ.get(RELEASE_URL_ENV, "").strip()
                    or DEFAULT_RELEASE_ARCHIVE_URL
                )
                sums_url = (
                    (sha256_url or "").strip()
                    or os.environ.get(RELEASE_SHA256SUMS_URL_ENV, "").strip()
                    or DEFAULT_RELEASE_SHA256SUMS_URL
                )
                archive_name = os.path.basename(dl_url.split("?", 1)[0]) or "AutoRefineMacRecorder-macos-arm64.zip"
                archive_path = os.path.join(work_dir, archive_name)
                try:
                    with urllib.request.urlopen(dl_url, timeout=60) as resp, open(archive_path, "wb") as out_fh:
                        shutil.copyfileobj(resp, out_fh)
                    expected_hash = sha256.strip().lower() if sha256 else ""
                    if not expected_hash:
                        with urllib.request.urlopen(sums_url, timeout=30) as sresp:
                            sums_text = sresp.read().decode("utf-8", errors="replace")
                        expected_hash = parse_sha256sums_entry(sums_text, archive_name)
                except (urllib.error.URLError, OSError, TimeoutError) as exc:
                    raise RuntimeError(f"Failed to download recorder release or checksums: {exc}") from exc
                actual_hash = compute_file_sha256(archive_path).lower()
                if actual_hash != expected_hash:
                    raise RuntimeError(
                        f"Downloaded archive SHA-256 mismatch: got {actual_hash}, expected {expected_hash}"
                    )
                verified_sha256 = actual_hash

            extract_dir = os.path.join(work_dir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            ditto_res = subprocess.run(
                ["ditto", "-x", "-k", archive_path, extract_dir], capture_output=True, text=True, check=False
            )
            if ditto_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to extract recorder archive: {(ditto_res.stderr or ditto_res.stdout).strip()}"
                )
            staged_app = _locate_extracted_app(extract_dir)

        subprocess.run(["xattr", "-dr", "com.apple.quarantine", staged_app], capture_output=True, text=True, check=False)

        sig_info = verify_recorder_app_signature(staged_app, require_release=require_release)
        if not sig_info.get("valid"):
            raise RuntimeError(f"Downloaded/staged recorder failed signature validation: {sig_info.get('reason')}")

        install_bundle_atomically(staged_app, dest_app)

    legacy_abs = os.path.abspath(LEGACY_APPLICATIONS_APP_PATH)
    legacy_removed = False
    if remove_legacy_applications and dest_app != legacy_abs and os.path.lexists(legacy_abs):
        shutil.rmtree(legacy_abs)
        legacy_removed = True

    return {
        "installed": True,
        "source_kind": source_kind,
        "app_path": dest_app,
        "sha256": verified_sha256,
        "quarantine_cleared": True,
        "legacy_removed": legacy_removed,
        "signature": sig_info,
    }


def uninstall_recorder_app(
    app_path: str | None = None,
    config_path: str | None = None,
    cache_dir: str | None = None,
    purge_config: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Stop running recorder processes and remove `.app` bundle, probe cache, and optional config."""
    resolved_app = resolve_expected_recorder_app_path(app_path)
    resolved_config = resolve_local_env_config_path(config_path)
    resolved_cache = (
        os.path.abspath(os.path.expanduser(cache_dir))
        if cache_dir
        else os.path.abspath(os.path.expanduser(os.path.join("~", ".cache", "auto-refine")))
    )

    stopped_processes = False
    if not dry_run:
        pkill_res = subprocess.run(["pkill", "-x", "AutoRefineMacRecorder"], capture_output=True, text=True, check=False)
        stopped_processes = pkill_res.returncode == 0

    removed_paths: list[str] = []
    kept_paths: list[str] = []
    app_removed = False

    if os.path.lexists(resolved_app):
        if not dry_run:
            if os.path.isdir(resolved_app) and not os.path.islink(resolved_app):
                shutil.rmtree(resolved_app)
            else:
                os.unlink(resolved_app)
        removed_paths.append(resolved_app)
        app_removed = True

    if os.path.lexists(resolved_cache):
        if not dry_run:
            if os.path.isdir(resolved_cache) and not os.path.islink(resolved_cache):
                shutil.rmtree(resolved_cache)
            else:
                os.unlink(resolved_cache)
        removed_paths.append(resolved_cache)

    config_removed = False
    if os.path.lexists(resolved_config):
        if purge_config:
            if not dry_run:
                os.remove(resolved_config)
            removed_paths.append(resolved_config)
            config_removed = True
        else:
            kept_paths.append(resolved_config)

    if app_removed:
        parent_dir = os.path.dirname(resolved_app)
        if os.path.basename(parent_dir) == "AutoRefine" and os.path.isdir(parent_dir):
            if not dry_run:
                if not os.listdir(parent_dir):
                    os.rmdir(parent_dir)
                    removed_paths.append(parent_dir)
            else:
                removed_children = {os.path.basename(resolved_app)}
                if config_removed and os.path.dirname(resolved_config) == parent_dir:
                    removed_children.add(os.path.basename(resolved_config))
                if not [entry for entry in os.listdir(parent_dir) if entry not in removed_children]:
                    removed_paths.append(parent_dir)

    return {
        "dry_run": bool(dry_run),
        "stopped_processes": stopped_processes,
        "app_path": resolved_app,
        "cache_dir": resolved_cache,
        "config_path": resolved_config,
        "removed_paths": removed_paths,
        "kept_paths": kept_paths,
    }


# --- capture/macos_doctor.py ---

def check_unlocked_desktop_session() -> dict[str, Any]:
    """Verify the target macOS host has an active unlocked Aqua GUI session for the current user."""
    current_user = getpass.getuser()
    stat_res = subprocess.run(["stat", "-f", "%Su", "/dev/console"], capture_output=True, text=True, check=False)
    console_user = stat_res.stdout.strip()
    if stat_res.returncode != 0 or not console_user or console_user in ("root", "loginwindow"):
        return {
            "unlocked": False,
            "current_user": current_user,
            "console_user": console_user or None,
            "screen_locked": True,
            "reason": f"No active GUI desktop user on /dev/console (got {console_user!r}, expected {current_user!r})",
        }
    if console_user != current_user:
        return {
            "unlocked": False,
            "current_user": current_user,
            "console_user": console_user,
            "screen_locked": True,
            "reason": f"Desktop /dev/console belongs to '{console_user}', not current user '{current_user}'",
        }

    ioreg_res = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True, check=False)
    ioreg_out = ioreg_res.stdout or ""
    if "CGSSessionScreenIsLocked = Yes" in ioreg_out or "IOConsoleLocked = Yes" in ioreg_out:
        return {
            "unlocked": False,
            "current_user": current_user,
            "console_user": console_user,
            "screen_locked": True,
            "reason": "Desktop GUI session is currently locked",
        }
    return {
        "unlocked": True,
        "current_user": current_user,
        "console_user": console_user,
        "screen_locked": False,
        "reason": None,
    }


def has_screen_capture_permission(recorder_app: str | None = None) -> bool:
    """Query Screen Recording permission from the `.app` bundle via LaunchServices."""
    try:
        app_path = resolve_recorder_app_path(recorder_app)
    except RuntimeError:
        return False

    with tempfile.TemporaryDirectory() as tmp_dir:
        perm_file = os.path.join(tmp_dir, "perm.txt")
        try:
            subprocess.run(
                ["open", "-n", "-g", "-W", app_path, "--args", "--check-permission", perm_file],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError):
            return False

        if not os.path.isfile(perm_file):
            return False
        try:
            with open(perm_file, "r", encoding="utf-8") as fh:
                return fh.read().strip() == "1"
        except OSError:
            return False


def run_smoke_frame_check(app_path: str, timeout_sec: float = 2.5) -> dict[str, Any]:
    """Verify non-blocking 1-frame ScreenCaptureKit capture (catches 30-day consent modals)."""
    bounded = max(0.2, float(timeout_sec))
    with tempfile.TemporaryDirectory() as tmp_dir:
        out_json = os.path.join(tmp_dir, "smoke.json")
        try:
            subprocess.run(
                [
                    "open",
                    "-n",
                    "-g",
                    "-W",
                    app_path,
                    "--args",
                    "--smoke-frame",
                    out_json,
                    "--timeout-sec",
                    f"{bounded:.2f}",
                ],
                capture_output=True,
                text=True,
                timeout=bounded + 1.5,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {
                "ok": False,
                "reason": "timeout_or_consent_required",
                "message": f"Smoke frame check failed: {exc}",
            }

        if not os.path.isfile(out_json):
            return {"ok": False, "reason": "no_output", "message": "Smoke frame probe exited without writing status JSON."}
        try:
            with open(out_json, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            if isinstance(payload, dict):
                return payload
        except (OSError, ValueError) as exc:
            return {"ok": False, "reason": "invalid_output", "message": str(exc)}
        return {"ok": False, "reason": "invalid_output", "message": "Malformed smoke JSON"}


def detect_virtual_machine_environment() -> dict[str, Any]:
    """Detect whether the current macOS runtime is inside a virtual machine."""
    try:
        res = subprocess.run(
            ["sysctl", "-n", "kern.hv_vmm_present"], capture_output=True, text=True, timeout=3.0, check=False
        )
        is_vm = res.returncode == 0 and res.stdout.strip() == "1"
    except (subprocess.TimeoutExpired, OSError):
        is_vm = False
    return {"is_vm": is_vm}


def _parse_entitlements_output(raw_text: str) -> dict[str, Any]:
    start = raw_text.find("<?xml")
    if start == -1:
        start = raw_text.find("<plist")
    if start != -1:
        end = raw_text.rfind("</plist>")
        snippet = raw_text[start : end + len("</plist>")] if end != -1 else raw_text[start:]
        try:
            data = plistlib.loads(snippet.encode("utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    entitlements: dict[str, Any] = {}
    for key in ("com.apple.security.cs.disable-library-validation", "com.apple.security.get-task-allow"):
        if re.search(rf"{re.escape(key)}\s*[:=]\s*true", raw_text, re.IGNORECASE):
            entitlements[key] = True
    return entitlements


def check_probe_compatibility(target_app: str | None = None) -> dict[str, Any]:
    """Check compiler availability, SIP status, and optional target app hardened-runtime injection compatibility."""
    clang_res = subprocess.run(["xcrun", "--find", "clang"], capture_output=True, text=True, check=False)
    clang_path = (clang_res.stdout or "").strip() or None
    clang_available = clang_res.returncode == 0 and bool(clang_path)

    sip_res = subprocess.run(["csrutil", "status"], capture_output=True, text=True, check=False)
    sip_out = "\n".join(p for p in (sip_res.stdout, sip_res.stderr) if p).strip()
    sip_lower = sip_out.lower()
    sip_enabled = False if "disabled" in sip_lower else (True if "enabled" in sip_lower else None)

    resolved_target = os.path.abspath(os.path.expanduser(target_app)) if target_app else None
    target_exists = os.path.exists(resolved_target) if resolved_target else None
    hardened_runtime = False
    has_disable_library_validation = False
    has_get_task_allow = False
    hardened_runtime_blocks_injection = False

    if resolved_target and target_exists:
        dvv_res = subprocess.run(["codesign", "-dvv", resolved_target], capture_output=True, text=True, check=False)
        dvv_out = "\n".join(p for p in (dvv_res.stdout, dvv_res.stderr) if p).strip()
        hardened_runtime = bool(re.search(r"flags=[^\n]*\bruntime\b", dvv_out, re.IGNORECASE))

        ent_res = subprocess.run(
            ["codesign", "-d", "--entitlements", ":-", resolved_target], capture_output=True, text=True, check=False
        )
        ent_out = "\n".join(p for p in (ent_res.stdout, ent_res.stderr) if p).strip()
        ent_dict = _parse_entitlements_output(ent_out)
        has_disable_library_validation = bool(ent_dict.get("com.apple.security.cs.disable-library-validation"))
        has_get_task_allow = bool(ent_dict.get("com.apple.security.get-task-allow"))
        hardened_runtime_blocks_injection = bool(
            hardened_runtime and not (has_disable_library_validation or has_get_task_allow)
        )

    compatible = bool(
        clang_available and (resolved_target is None or (target_exists and not hardened_runtime_blocks_injection))
    )

    if compatible:
        recommended_fallback: str | None = None
        guidance = (
            "Probe injection prerequisites are satisfied (clang available; no blocking hardened runtime detected). "
            "If targeting a hardened binary later, use relaxed_debug_signing, isolated_vm, or --probe-mode off."
        )
    else:
        recommended_fallback = "--probe-mode off"
        reasons: list[str] = []
        if not clang_available:
            reasons.append("`xcrun --find clang` did not find a working C/Objective-C compiler")
        if resolved_target is not None and not target_exists:
            reasons.append(f"target app '{resolved_target}' does not exist")
        if hardened_runtime_blocks_injection:
            reasons.append(
                "target app enables Hardened Runtime (`flags=...runtime`) without "
                "`com.apple.security.cs.disable-library-validation` or `com.apple.security.get-task-allow`"
            )
        reason_text = "; ".join(reasons) if reasons else "probe injection prerequisites not met"
        guidance = (
            f"Probe injection incompatible ({reason_text}). "
            "Options: rebuild with `relaxed_debug_signing` (Debug signing with `get-task-allow` or "
            "`disable-library-validation`), run inside an `isolated_vm`, or fall back to `--probe-mode off`."
        )

    return {
        "compatible": compatible,
        "clang_available": clang_available,
        "clang_path": clang_path,
        "sip_enabled": sip_enabled,
        "sip_status": sip_out or None,
        "target_app": resolved_target,
        "target_exists": target_exists,
        "hardened_runtime": hardened_runtime,
        "has_disable_library_validation": has_disable_library_validation,
        "has_get_task_allow": has_get_task_allow,
        "hardened_runtime_blocks_injection": hardened_runtime_blocks_injection,
        "recommended_fallback": recommended_fallback,
        "guidance": guidance,
    }


def run_doctor(
    recorder_app: str | None = None,
    require_release_signature: bool = False,
    smoke_timeout_sec: float = 2.5,
    check_update: bool = False,
    check_probe_compat: bool = False,
    target_app: str | None = None,
) -> dict[str, Any]:
    """Strictly read-only diagnostic check for macOS Screen Recording readiness."""
    t_start = time.monotonic()
    resolved_app = resolve_expected_recorder_app_path(recorder_app)
    legacy_abs = os.path.abspath(LEGACY_APPLICATIONS_APP_PATH)
    legacy_duplicate = resolved_app != legacy_abs and os.path.exists(legacy_abs)
    vm_info = detect_virtual_machine_environment()
    vm_notice = VM_IMAGE_CAPTURE_BEHAVIOR_NOTICE if vm_info.get("is_vm") else None

    checks: dict[str, Any] = {
        "recorder_app": resolved_app,
        "legacy_duplicate_path": legacy_abs if legacy_duplicate else None,
        "legacy_duplicate_present": legacy_duplicate,
        "virtual_machine": vm_info,
        "installed": False,
        "signature": None,
        "multimedia_tools": {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe")},
        "desktop_session": None,
        "preflight_permission": None,
        "smoke_frame": None,
    }
    if check_probe_compat:
        checks["probe_compat"] = check_probe_compatibility(target_app=target_app)

    def _finish(status: str, exit_code: int, remediation: str) -> dict[str, Any]:
        if check_update and "update" not in checks:
            checks["update"] = check_recorder_update(app_path=resolved_app, timeout_sec=3.0)
        final_remediation = remediation
        if vm_notice and exit_code == EXIT_PERMISSION_OR_CONSENT:
            final_remediation = f"{remediation} VM image note: {vm_notice}" if remediation else vm_notice
        return {
            "status": status,
            "exit_code": exit_code,
            "host_id": host_machine_id(),
            "elapsed_sec": round(time.monotonic() - t_start, 3),
            "recorder_app": resolved_app,
            "checks": checks,
            "vm_image_notice": vm_notice,
            "remediation": final_remediation,
        }

    if legacy_duplicate:
        return _finish(
            "duplicate_legacy_app",
            EXIT_DUPLICATE_LEGACY_APP,
            f"Remove legacy bundle '{legacy_abs}' (or pass --remove-legacy-applications to install-recorder) "
            "to avoid duplicate Screen Recording toggles in System Settings.",
        )

    exec_path = os.path.join(resolved_app, "Contents", "MacOS", "AutoRefineMacRecorder")
    installed = os.path.isdir(resolved_app) and os.path.isfile(exec_path)
    checks["installed"] = installed
    if not installed:
        return _finish(
            "recorder_missing",
            EXIT_RECORDER_MISSING,
            f"Run `record_macos_probe.py install-recorder` to install AutoRefineMacRecorder.app at '{resolved_app}'.",
        )

    sig_info = verify_recorder_app_signature(resolved_app, require_release=require_release_signature)
    checks["signature"] = sig_info
    if not sig_info.get("valid"):
        return _finish(
            "signature_or_quarantine_invalid",
            EXIT_SIGNATURE_OR_QUARANTINE,
            f"Reinstall a verified signed bundle to '{resolved_app}' (reason: {sig_info.get('reason')}).",
        )

    if not checks["multimedia_tools"]["ffmpeg"] or not checks["multimedia_tools"]["ffprobe"]:
        return _finish(
            "multimedia_tools_missing",
            EXIT_MULTIMEDIA_TOOLS_MISSING,
            "Install `ffmpeg` and `ffprobe` on the target macOS host so recorded videos can be sliced.",
        )

    session_info = check_unlocked_desktop_session()
    checks["desktop_session"] = session_info
    if not session_info.get("unlocked"):
        return _finish(
            "desktop_session_locked_or_missing",
            EXIT_DESKTOP_SESSION_LOCKED,
            f"Ensure target user desktop session is logged in and unlocked ({session_info.get('reason')}).",
        )

    preflight_ok = has_screen_capture_permission(resolved_app)
    checks["preflight_permission"] = preflight_ok
    if not preflight_ok:
        return _finish(
            "permission_or_consent_required",
            EXIT_PERMISSION_OR_CONSENT,
            "Run `record_macos_probe.py request-permission` (or toggle AutoRefineMacRecorder in System Settings > "
            "Privacy & Security > Screen & System Audio Recording).",
        )

    smoke_info = run_smoke_frame_check(resolved_app, timeout_sec=smoke_timeout_sec)
    checks["smoke_frame"] = smoke_info
    if not smoke_info.get("ok"):
        if smoke_info.get("reason") == "system_consent_modal_present":
            modal = smoke_info.get("modal") or {}
            modal_owner = modal.get("owner") or "UserNotificationCenter"
            modal_layer = modal.get("layer")
            modal_desc = f"{modal_owner} (layer {modal_layer})" if modal_layer is not None else str(modal_owner)
            remediation_msg = (
                f"Blocking macOS system dialog detected on screen ({modal_desc}). "
                'Click Allow on the on-screen "AutoRefineMacRecorder is requesting to bypass the system private window picker '
                'and directly access your screen and audio" dialog in the target desktop GUI window, then re-run doctor.'
            )
        else:
            remediation_msg = (
                f"Live 1-frame capture blocked ({smoke_info.get('message')}). Re-confirm Screen Recording in System Settings "
                f"or reset TCC via `tccutil reset ScreenCapture {sig_info.get('bundle_id')}`."
            )
        return _finish("permission_or_consent_required", EXIT_PERMISSION_OR_CONSENT, remediation_msg)

    if check_probe_compat:
        compat_info = checks.get("probe_compat") or {}
        if not compat_info.get("compatible"):
            return _finish(
                "probe_compat_failed",
                EXIT_PROBE_COMPAT,
                str(compat_info.get("guidance") or "macOS probe compatibility check failed."),
            )

    return _finish("ready", EXIT_READY, "")


def request_screen_capture_permission(
    recorder_app: str | None = None,
    open_settings: bool = True,
) -> dict[str, Any]:
    """Register `AutoRefineMacRecorder.app` into Screen Recording settings and guide grant/recovery."""
    app_path = resolve_recorder_app_path(recorder_app)
    bundle_id = read_bundle_id_from_app(app_path) or DEFAULT_RECORDER_BUNDLE_ID

    granted = False
    with tempfile.TemporaryDirectory() as tmp_dir:
        perm_file = os.path.join(tmp_dir, "perm.txt")
        subprocess.run(
            ["open", "-n", "-g", "-W", app_path, "--args", "--request-permission", perm_file],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if os.path.isfile(perm_file):
            with open(perm_file, "r", encoding="utf-8") as fh:
                granted = fh.read().strip() == "1"

    settings_opened = False
    if not granted and open_settings:
        res = subprocess.run(
            ["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"],
            capture_output=True,
            text=True,
            check=False,
        )
        settings_opened = res.returncode == 0

    vm_info = detect_virtual_machine_environment()
    vm_notice = VM_IMAGE_CAPTURE_BEHAVIOR_NOTICE if vm_info.get("is_vm") else None
    second_approval_notice = (
        "Enabling the System Settings toggle is only step 1 of 2 on macOS 15+. "
        "You MUST run `record_macos_probe.py doctor` next, click Allow if macOS shows the "
        "'requesting to bypass the system private window picker' dialog, and confirm `doctor` "
        "exits 0 before running unattended captures or saving a VM snapshot."
    )

    recovery = ""
    if not granted:
        recovery = (
            "Enable 'AutoRefineMacRecorder' in System Settings > Privacy & Security > Screen & System Audio Recording. "
            f"If the toggle is missing or permission was previously denied/expired, run "
            f"`tccutil reset ScreenCapture {bundle_id}` and re-run request-permission. "
            f"{second_approval_notice}"
        )
        if vm_notice:
            recovery = f"{recovery} VM image note: {vm_notice}"
    return {
        "granted": granted,
        "recorder_app": app_path,
        "bundle_id": bundle_id,
        "settings_opened": settings_opened,
        "virtual_machine": vm_info,
        "second_approval_notice": second_approval_notice,
        "vm_image_notice": vm_notice,
        "recovery": recovery,
    }


# --- capture/macos_recorder.py ---

def _create_control_socket() -> tuple[socket.socket, str]:
    sock_path = f"/tmp/ar-rec-{os.getpid()}-{uuid.uuid4().hex[:8]}.sock"
    if len(sock_path.encode("utf-8")) >= 104:
        raise RuntimeError(f"Control socket path exceeds macOS sun_path limit: {sock_path!r}")
    if os.path.lexists(sock_path):
        os.unlink(sock_path)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(sock_path)
        srv.listen(1)
    except Exception:
        srv.close()
        if os.path.lexists(sock_path):
            os.unlink(sock_path)
        raise
    return srv, sock_path


def _recv_json_line(conn: socket.socket, buf: bytearray, deadline: float, label: str) -> dict[str, Any]:
    while b"\n" not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise TimeoutError(f"Timed out waiting for {label}")
        conn.settimeout(remaining)
        chunk = conn.recv(4096)
        if not chunk:
            raise EOFError(f"Recorder closed control socket unexpectedly while waiting for {label}")
        buf.extend(chunk)
    nl_idx = buf.index(b"\n")
    raw_line = bytes(buf[:nl_idx]).decode("utf-8", errors="replace").strip()
    del buf[: nl_idx + 1]
    if not raw_line:
        raise ValueError(f"Empty JSON control line received for {label}")
    return json.loads(raw_line)


def _terminate_recorder_pid(pid: int | None) -> None:
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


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
    recorder_app: str | None = None,
) -> dict[str, Any]:
    """Record one macOS UI test case into `<run_dir>/cases/<case_id>/` using `AutoRefineMacRecorder.app`."""
    if not command:
        raise ValueError("A target command is required after `--`.")

    resolved_app = resolve_recorder_app_path(recorder_app)
    if not has_screen_capture_permission(resolved_app):
        raise RuntimeError(
            f"macOS Screen Recording permission is required for '{resolved_app}' "
            "(AutoRefineMacRecorder). Grant Screen Recording permission to AutoRefineMacRecorder "
            "in System Settings > Privacy & Security > Screen & System Audio Recording, "
            "or pre-bake it into the macOS VM image."
        )

    if probe_mode not in ("direct", "harness", "off"):
        raise ValueError(f"Unsupported probe mode: {probe_mode}")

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
        info = build_macos_probe()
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
    server_sock, sock_path = _create_control_socket()
    conn: socket.socket | None = None
    rx_buf = bytearray()
    recorder_pid: int | None = None
    stop_completed = False

    try:
        deadline = time.monotonic() + max(0.01, float(startup_timeout_sec))
        server_sock.settimeout(max(0.01, deadline - time.monotonic()))
        t_before_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        launch_res = subprocess.run(
            ["open", "-n", "-g", resolved_app, "--args", "--output", video_path, "--control-socket", sock_path],
            capture_output=True,
            text=True,
            check=False,
        )
        if launch_res.returncode != 0:
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} LaunchServices open failed "
                f"(rc={launch_res.returncode}, stderr={launch_res.stderr.strip()!r})"
            )

        try:
            conn, _ = server_sock.accept()
            ack_payload = _recv_json_line(conn, rx_buf, deadline, "Frame-0 startup handshake")
        except (TimeoutError, socket.timeout, EOFError, ValueError, OSError) as exc:
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} failed Frame-0 startup handshake ({type(exc).__name__}: {exc})"
            ) from exc

        t_after_start = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        if isinstance(ack_payload.get("pid"), int):
            recorder_pid = int(ack_payload["pid"])
        if ack_payload.get("event") == "error":
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} failed to start capture: {ack_payload.get('message', 'unknown error')}"
            )
        if ack_payload.get("event") != "recording_started" or "frame0_media_time" not in ack_payload:
            raise RuntimeError(f"Unexpected {NATIVE_RECORDER_BACKEND} handshake payload: {ack_payload!r}")

        frame0_media = float(ack_payload["frame0_media_time"])
        if not (t_before_start - 0.1 <= frame0_media <= t_after_start + 0.1):
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} Frame-0 timestamp {frame0_media} outside handshake bracket "
                f"[{t_before_start}, {t_after_start}]"
            )
        record_start_media_time = frame0_media
        recorder_notes["handshake"] = ack_payload

        if lead_in_sec > 0.0:
            time.sleep(lead_in_sec)

        cmd_proc = subprocess.run(
            command, env=cmd_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False
        )
        with open(test_log_path, "w", encoding="utf-8") as fh:
            fh.write(cmd_proc.stdout or "")

        if settle_after_sec > 0.0:
            time.sleep(settle_after_sec)

        t_before_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        try:
            assert conn is not None
            conn.sendall(b"stop\n")
            stop_payload = _recv_json_line(conn, rx_buf, time.monotonic() + 15.0, "recording_stopped confirmation")
        except (TimeoutError, socket.timeout, EOFError, ValueError, OSError) as exc:
            raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} failed on stop ({type(exc).__name__}: {exc})") from exc
        t_after_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        stop_completed = True
        recorder_notes["stop"] = stop_payload

        if stop_payload.get("event") != "recording_stopped" or stop_payload.get("ok") is not True:
            raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} failed finalizing {video_path}: {stop_payload!r}")
    finally:
        if not stop_completed and recorder_pid is not None:
            _terminate_recorder_pid(recorder_pid)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        try:
            server_sock.close()
        except OSError:
            pass
        if os.path.lexists(sock_path):
            try:
                os.unlink(sock_path)
            except OSError:
                pass

    if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
        raise RuntimeError(f"Recorded video is missing or empty ({video_path}); details={recorder_notes}")

    if probe_active and not has_valid_probe_init(probe_log_path):
        raise RuntimeError(
            f"Probe was enabled (mode={probe_mode}) for case '{case_slug}', "
            f"but '{probe_log_path}' (AUTO_REFINE_PROBE_LOG) is missing a valid probe_init event. "
            f"Verify DYLD_INSERT_LIBRARIES and AUTO_REFINE_PROBE_LOG forwarding, and inspect '{test_log_path}'."
        )

    rec_meta = {
        "case_id": case_slug,
        "platform": "macos",
        "recorder": NATIVE_RECORDER_BACKEND,
        "recorder_app": resolved_app,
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

    manifest = load_or_init_manifest(run_abs, platform="macos", udid=NATIVE_RECORDER_BACKEND)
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
        "recorder_app": resolved_app,
        "record_start_media_time": record_start_media_time,
    }
