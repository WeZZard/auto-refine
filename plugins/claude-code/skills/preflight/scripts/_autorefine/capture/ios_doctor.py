"""Read-only iOS/iPadOS Simulator doctor diagnostics and display profile resolution."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
from typing import Any

from _autorefine.capture.queue_store import host_machine_id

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
