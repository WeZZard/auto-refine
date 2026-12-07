#!/usr/bin/env python3
"""
Synchronized macOS screen capture, AppKit probe injection, and run layout helper.

Writes the standard `auto-refine` capture structure under `.auto-refine/runs/`:
  <task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/run-<N>/cases/<case_id>/

Uses strictly native ScreenCaptureKit via the signed `AutoRefineMacRecorder.app`
bundle (`SCStream` + `AVAssetWriter`, `target_fps: 60`) launched through macOS
LaunchServices (`open -n -g`) so TCC attributes Screen Recording permission to
the `.app` bundle rather than the calling shell. Communicates over a short-path
`AF_UNIX` `SOCK_STREAM` control socket anchored to `CLOCK_UPTIME_RAW` via
Frame-0 `CMSampleBufferGetPresentationTimeStamp` handshake to align with
`AutoRefineMacContinuityProbe.m` (`CACurrentMediaTime()`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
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
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import record_ios_probe  # noqa: E402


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
DEFAULT_RELEASE_SHA256SUMS_URL = (
    "https://github.com/WeZZard/auto-refine/releases/latest/download/SHA256SUMS"
)
DEFAULT_RELEASE_API_URL = (
    "https://api.github.com/repos/WeZZard/auto-refine/releases/latest"
)
RELEASE_URL_ENV = "AUTO_REFINE_MAC_RECORDER_URL"
RELEASE_SHA256SUMS_URL_ENV = "AUTO_REFINE_MAC_RECORDER_SHA256SUMS_URL"
RELEASE_API_URL_ENV = "AUTO_REFINE_MAC_RECORDER_RELEASE_API_URL"

LOCAL_ENV_CONFIG_PATH = os.path.join("~", ".config", "auto-refine", "macos-env.json")
LOCAL_ENV_CONFIG_ENV = "AUTO_REFINE_LOCAL_CONFIG"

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
    "macOS 15+ does not show its second confirmation dialog (\"AutoRefineMacRecorder is requesting to bypass the system private window picker "
    "and directly access your screen and audio\") until an actual screen capture runs. Sealing or snapshotting a VM right after toggling "
    "System Settings leaves that second prompt unapproved and blocks clones on first capture—always run `record_macos_probe.py doctor`, "
    "click Allow on the popup, and re-run `doctor` until it exits 0 before shutting down and saving the VM image. "
    "(2) On a daily-use personal Mac, routine captures keep advancing macOS's last-used timestamp so users rarely see the 30-day (2592000 seconds) "
    "inactivity reminder again. Saving a VM base image or snapshot freezes that timestamp on disk, so clones booted more than 30 days after the base image "
    "was saved appear idle for >30 days to macOS and re-display the confirmation dialog unless you boot the writable base image in GUI to click Allow "
    "and re-save it cleanly, or enroll the VM fleet in MDM with Apple's com.apple.applicationaccess `forceBypassScreenCaptureAlert` restriction enabled."
)


def resolve_expected_recorder_app_path(recorder_app: str | None = None) -> str:
    """Resolve the configured `AutoRefineMacRecorder.app` path without requiring it on disk."""
    raw = (recorder_app or "").strip() or os.environ.get(RECORDER_APP_ENV, "").strip() or DEFAULT_RECORDER_APP_PATH
    return os.path.abspath(os.path.expanduser(raw))


def resolve_expected_recorder_bundle_id(bundle_id: str | None = None) -> str:
    """Resolve expected CFBundleIdentifier for `AutoRefineMacRecorder.app`."""
    raw = (bundle_id or "").strip() or os.environ.get(RECORDER_BUNDLE_ID_ENV, "").strip() or DEFAULT_RECORDER_BUNDLE_ID
    return raw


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


def _read_bundle_id_from_app(app_path: str) -> str | None:
    plist_path = os.path.join(app_path, "Contents", "Info.plist")
    if not os.path.isfile(plist_path):
        return None
    try:
        with open(plist_path, "rb") as pfh:
            plist_data = plistlib.load(pfh)
        val = str(plist_data.get("CFBundleIdentifier") or "").strip()
        return val or None
    except Exception:
        return None


def _compute_file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_sha256sums_entry(text: str, filename: str) -> str:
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
    actual_bundle_id = _read_bundle_id_from_app(resolved_app)
    if actual_bundle_id and actual_bundle_id != expected_bundle_id:
        return {
            "valid": False,
            "bundle_id": actual_bundle_id,
            "expected_bundle_id": expected_bundle_id,
            "has_quarantine": False,
            "require_release": require_release,
            "designated_requirement": None,
            "reason": f"Unexpected CFBundleIdentifier '{actual_bundle_id}' (expected '{expected_bundle_id}')",
        }

    xattr_res = subprocess.run(
        ["xattr", "-p", "com.apple.quarantine", resolved_app],
        capture_output=True,
        text=True,
        check=False,
    )
    if xattr_res.returncode == 0:
        return {
            "valid": False,
            "bundle_id": actual_bundle_id or expected_bundle_id,
            "expected_bundle_id": expected_bundle_id,
            "has_quarantine": True,
            "require_release": require_release,
            "designated_requirement": None,
            "reason": f"App carries com.apple.quarantine attribute ({xattr_res.stdout.strip()!r})",
        }

    verify_res = subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", resolved_app],
        capture_output=True,
        text=True,
        check=False,
    )
    if verify_res.returncode != 0:
        return {
            "valid": False,
            "bundle_id": actual_bundle_id or expected_bundle_id,
            "expected_bundle_id": expected_bundle_id,
            "has_quarantine": False,
            "require_release": require_release,
            "designated_requirement": None,
            "reason": f"codesign --verify failed: {(verify_res.stderr or verify_res.stdout).strip()}",
        }

    dr_res = subprocess.run(
        ["codesign", "-dr", "-", resolved_app],
        capture_output=True,
        text=True,
        check=False,
    )
    dr_out = "\n".join(part for part in (dr_res.stdout, dr_res.stderr) if part).strip()
    if dr_res.returncode != 0:
        return {
            "valid": False,
            "bundle_id": actual_bundle_id or expected_bundle_id,
            "expected_bundle_id": expected_bundle_id,
            "has_quarantine": False,
            "require_release": require_release,
            "designated_requirement": dr_out or None,
            "reason": f"codesign -dr - failed: {dr_out}",
        }

    if "cdhash" in dr_out.lower():
        return {
            "valid": False,
            "bundle_id": actual_bundle_id or expected_bundle_id,
            "expected_bundle_id": expected_bundle_id,
            "has_quarantine": False,
            "require_release": require_release,
            "designated_requirement": dr_out,
            "reason": "Designated Requirement contains cdhash (breaks TCC persistence across rebuilds)",
        }

    expected_ident = f'identifier "{expected_bundle_id}"'
    if expected_ident not in dr_out or not any(
        marker in dr_out for marker in ("anchor apple", "subject.OU", "certificate")
    ):
        return {
            "valid": False,
            "bundle_id": actual_bundle_id or expected_bundle_id,
            "expected_bundle_id": expected_bundle_id,
            "has_quarantine": False,
            "require_release": require_release,
            "designated_requirement": dr_out,
            "reason": f"Designated Requirement missing expected {expected_ident} or Apple certificate anchor",
        }

    if require_release:
        staple_res = subprocess.run(
            ["xcrun", "stapler", "validate", resolved_app],
            capture_output=True,
            text=True,
            check=False,
        )
        if staple_res.returncode != 0:
            return {
                "valid": False,
                "bundle_id": actual_bundle_id or expected_bundle_id,
                "expected_bundle_id": expected_bundle_id,
                "has_quarantine": False,
                "require_release": True,
                "designated_requirement": dr_out,
                "reason": f"stapler validate failed: {(staple_res.stderr or staple_res.stdout).strip()}",
            }
        spctl_res = subprocess.run(
            ["spctl", "-a", "-vv", resolved_app],
            capture_output=True,
            text=True,
            check=False,
        )
        if spctl_res.returncode != 0:
            return {
                "valid": False,
                "bundle_id": actual_bundle_id or expected_bundle_id,
                "expected_bundle_id": expected_bundle_id,
                "has_quarantine": False,
                "require_release": True,
                "designated_requirement": dr_out,
                "reason": f"spctl Gatekeeper check failed: {(spctl_res.stderr or spctl_res.stdout).strip()}",
            }

    return {
        "valid": True,
        "bundle_id": actual_bundle_id or expected_bundle_id,
        "expected_bundle_id": expected_bundle_id,
        "has_quarantine": False,
        "require_release": require_release,
        "designated_requirement": dr_out,
        "reason": None,
    }


def check_unlocked_desktop_session() -> dict[str, Any]:
    """Verify the target macOS host has an active unlocked Aqua GUI session for the current user."""
    current_user = getpass.getuser()
    stat_res = subprocess.run(
        ["stat", "-f", "%Su", "/dev/console"],
        capture_output=True,
        text=True,
        check=False,
    )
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

    ioreg_res = subprocess.run(
        ["ioreg", "-n", "Root", "-d1"],
        capture_output=True,
        text=True,
        check=False,
    )
    ioreg_out = ioreg_res.stdout or ""
    screen_locked = (
        "CGSSessionScreenIsLocked = Yes" in ioreg_out
        or "IOConsoleLocked = Yes" in ioreg_out
    )
    if screen_locked:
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
                [
                    "open",
                    "-n",
                    "-g",
                    "-W",
                    app_path,
                    "--args",
                    "--check-permission",
                    perm_file,
                ],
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
            return {
                "ok": False,
                "reason": "no_output",
                "message": "Smoke frame probe exited without writing status JSON.",
            }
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
            ["sysctl", "-n", "kern.hv_vmm_present"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        is_vm = res.returncode == 0 and res.stdout.strip() == "1"
    except (subprocess.TimeoutExpired, OSError):
        is_vm = False
    return {"is_vm": is_vm}


_SEMVER_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")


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
    is_final = 1 if pre is None else 0
    return (tuple(nums), is_final, pre or "")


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
        (release_api_url or "").strip()
        or os.environ.get(RELEASE_API_URL_ENV, "").strip()
        or DEFAULT_RELEASE_API_URL
    )
    bounded_timeout = max(0.1, float(timeout_sec))

    try:
        if opener is not None:
            resp = opener(api_url, timeout=bounded_timeout)
        else:
            req = urllib.request.Request(
                api_url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "auto-refine",
                },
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
        update_available = bool(installed_parsed is not None and latest_parsed > installed_parsed)
        return {
            "checked": True,
            "update_available": update_available,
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
    for key in (
        "com.apple.security.cs.disable-library-validation",
        "com.apple.security.get-task-allow",
    ):
        if re.search(rf"{re.escape(key)}\s*[:=]\s*true", raw_text, re.IGNORECASE):
            entitlements[key] = True
    return entitlements


def check_probe_compatibility(target_app: str | None = None) -> dict[str, Any]:
    """Check compiler availability, SIP status, and optional target app hardened-runtime injection compatibility."""
    clang_res = subprocess.run(
        ["xcrun", "--find", "clang"],
        capture_output=True,
        text=True,
        check=False,
    )
    clang_path = (clang_res.stdout or "").strip() or None
    clang_available = clang_res.returncode == 0 and bool(clang_path)

    sip_res = subprocess.run(
        ["csrutil", "status"],
        capture_output=True,
        text=True,
        check=False,
    )
    sip_out = "\n".join(p for p in (sip_res.stdout, sip_res.stderr) if p).strip()
    sip_lower = sip_out.lower()
    sip_enabled: bool | None
    if "disabled" in sip_lower:
        sip_enabled = False
    elif "enabled" in sip_lower:
        sip_enabled = True
    else:
        sip_enabled = None

    resolved_target = os.path.abspath(os.path.expanduser(target_app)) if target_app else None
    target_exists: bool | None = os.path.exists(resolved_target) if resolved_target else None
    hardened_runtime = False
    has_disable_library_validation = False
    has_get_task_allow = False
    hardened_runtime_blocks_injection = False

    if resolved_target and target_exists:
        dvv_res = subprocess.run(
            ["codesign", "-dvv", resolved_target],
            capture_output=True,
            text=True,
            check=False,
        )
        dvv_out = "\n".join(p for p in (dvv_res.stdout, dvv_res.stderr) if p).strip()
        hardened_runtime = bool(re.search(r"flags=[^\n]*\bruntime\b", dvv_out, re.IGNORECASE))

        ent_res = subprocess.run(
            ["codesign", "-d", "--entitlements", ":-", resolved_target],
            capture_output=True,
            text=True,
            check=False,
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
        "multimedia_tools": {
            "ffmpeg": shutil.which("ffmpeg"),
            "ffprobe": shutil.which("ffprobe"),
        },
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
            final_remediation = (
                f"{remediation} VM image note: {vm_notice}" if remediation else vm_notice
            )
        import work_queue  # noqa: E402
        return {
            "status": status,
            "exit_code": exit_code,
            "host_id": work_queue.host_machine_id(),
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
            modal_desc = (
                f"{modal_owner} (layer {modal_layer})" if modal_layer is not None else str(modal_owner)
            )
            remediation_msg = (
                f"Blocking macOS system dialog detected on screen ({modal_desc}). "
                "Click Allow on the on-screen \"AutoRefineMacRecorder is requesting to bypass the system private window picker "
                "and directly access your screen and audio\" dialog in the target desktop GUI window, then re-run doctor."
            )
        else:
            remediation_msg = (
                f"Live 1-frame capture blocked ({smoke_info.get('message')}). Re-confirm Screen Recording in System Settings "
                f"or reset TCC via `tccutil reset ScreenCapture {sig_info.get('bundle_id')}`."
            )
        return _finish(
            "permission_or_consent_required",
            EXIT_PERMISSION_OR_CONSENT,
            remediation_msg,
        )

    if check_probe_compat:
        compat_info = checks.get("probe_compat") or {}
        if not compat_info.get("compatible"):
            return _finish(
                "probe_compat_failed",
                EXIT_PROBE_COMPAT,
                str(compat_info.get("guidance") or "macOS probe compatibility check failed."),
            )

    return _finish("ready", EXIT_READY, "")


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


def _install_bundle_atomically(staged_app: str, dest_app: str) -> None:
    parent_dir = os.path.dirname(dest_app)
    os.makedirs(parent_dir, exist_ok=True)
    pid = os.getpid()
    staging_copy = os.path.join(parent_dir, f".AutoRefineMacRecorder.staging.{pid}.app")
    backup_copy = os.path.join(parent_dir, f".AutoRefineMacRecorder.backup.{pid}.app")
    for p in (staging_copy, backup_copy):
        if os.path.lexists(p):
            shutil.rmtree(p)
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
    sources_specified = sum(bool(x) for x in (from_archive, from_app, release_url))
    if sources_specified > 1:
        raise ValueError("Specify at most one of from_archive, from_app, or release_url.")

    require_release = not allow_dev_signed

    with tempfile.TemporaryDirectory() as work_dir:
        staged_dir = os.path.join(work_dir, "staged")
        os.makedirs(staged_dir, exist_ok=True)
        verified_sha256: str | None = None
        source_kind = "release"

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
                actual_hash = _compute_file_sha256(archive_path).lower()
                if sha256:
                    expected_hash = sha256.strip().lower()
                    if actual_hash != expected_hash:
                        raise RuntimeError(
                            f"SHA-256 mismatch for '{archive_path}': got {actual_hash}, expected {expected_hash}"
                        )
                verified_sha256 = actual_hash
            else:
                source_kind = "release_download"
                dl_url = (release_url or "").strip() or os.environ.get(RELEASE_URL_ENV, "").strip() or DEFAULT_RELEASE_ARCHIVE_URL
                sums_url = (sha256_url or "").strip() or os.environ.get(RELEASE_SHA256SUMS_URL_ENV, "").strip() or DEFAULT_RELEASE_SHA256SUMS_URL
                archive_name = os.path.basename(dl_url.split("?", 1)[0]) or "AutoRefineMacRecorder-macos-arm64.zip"
                archive_path = os.path.join(work_dir, archive_name)
                try:
                    with urllib.request.urlopen(dl_url, timeout=60) as resp, open(archive_path, "wb") as out_fh:
                        shutil.copyfileobj(resp, out_fh)
                    expected_hash = sha256.strip().lower() if sha256 else ""
                    if not expected_hash:
                        with urllib.request.urlopen(sums_url, timeout=30) as sresp:
                            sums_text = sresp.read().decode("utf-8", errors="replace")
                        expected_hash = _parse_sha256sums_entry(sums_text, archive_name)
                except (urllib.error.URLError, OSError, TimeoutError) as exc:
                    raise RuntimeError(f"Failed to download recorder release or checksums: {exc}") from exc
                actual_hash = _compute_file_sha256(archive_path).lower()
                if actual_hash != expected_hash:
                    raise RuntimeError(
                        f"Downloaded archive SHA-256 mismatch: got {actual_hash}, expected {expected_hash}"
                    )
                verified_sha256 = actual_hash

            extract_dir = os.path.join(work_dir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            ditto_res = subprocess.run(
                ["ditto", "-x", "-k", archive_path, extract_dir],
                capture_output=True,
                text=True,
                check=False,
            )
            if ditto_res.returncode != 0:
                raise RuntimeError(f"Failed to extract recorder archive: {(ditto_res.stderr or ditto_res.stdout).strip()}")
            staged_app = _locate_extracted_app(extract_dir)

        # Unconditionally strip quarantine attributes before verifying and installing
        subprocess.run(
            ["xattr", "-dr", "com.apple.quarantine", staged_app],
            capture_output=True,
            text=True,
            check=False,
        )

        sig_info = verify_recorder_app_signature(staged_app, require_release=require_release)
        if not sig_info.get("valid"):
            raise RuntimeError(f"Downloaded/staged recorder failed signature validation: {sig_info.get('reason')}")

        _install_bundle_atomically(staged_app, dest_app)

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
        pkill_res = subprocess.run(
            ["pkill", "-x", "AutoRefineMacRecorder"],
            capture_output=True,
            text=True,
            check=False,
        )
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
                remaining = [entry for entry in os.listdir(parent_dir) if entry not in removed_children]
                if not remaining:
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


def request_screen_capture_permission(
    recorder_app: str | None = None,
    open_settings: bool = True,
) -> dict[str, Any]:
    """Register `AutoRefineMacRecorder.app` into Screen Recording settings and guide grant/recovery."""
    app_path = resolve_recorder_app_path(recorder_app)
    bundle_id = _read_bundle_id_from_app(app_path) or DEFAULT_RECORDER_BUNDLE_ID

    granted = False
    with tempfile.TemporaryDirectory() as tmp_dir:
        perm_file = os.path.join(tmp_dir, "perm.txt")
        subprocess.run(
            [
                "open",
                "-n",
                "-g",
                "-W",
                app_path,
                "--args",
                "--request-permission",
                perm_file,
            ],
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
            f"Enable 'AutoRefineMacRecorder' in System Settings > Privacy & Security > Screen & System Audio Recording. "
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


CLUSTER_PROVIDERS = frozenset({"mcp-relay", "relay", "cluster", "machctl", "machine-service"})


def _infer_provider_scope(mode: str, vm_provider: str | None = None) -> str:
    """Classify target topology scope so standalone VMs and orchestrated clusters never share verification."""
    if mode in ("local", "physical-mac"):
        return mode
    norm = (vm_provider or "").strip().lower()
    if norm in CLUSTER_PROVIDERS or norm.startswith(("cluster", "relay", "mcp-relay")):
        return "cluster"
    return "single-host-vm"


def _build_target_key(
    mode: str,
    vm_provider: str | None = None,
    vm_target: str | None = None,
    os_version: str | None = None,
) -> str:
    scope = _infer_provider_scope(mode, vm_provider)
    return f"{mode}:{scope}:{vm_provider or ''}:{vm_target or ''}:{os_version or ''}"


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
        resolved_mode = (
            raw_existing_mode
            if raw_existing_mode in ("local", "isolated-vm", "physical-mac")
            else "local"
        )
        resolved_provider = vm_provider if vm_provider is not None else existing.get("vm_provider")
        resolved_target = vm_target if vm_target is not None else existing.get("vm_target")
        if os_version is not None:
            resolved_os_version = (os_version.strip() or None) if isinstance(os_version, str) else os_version
        else:
            resolved_os_version = existing.get("os_version")

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    provider_scope = _infer_provider_scope(resolved_mode, resolved_provider)
    prev_scope = existing.get("provider_scope") or _infer_provider_scope(
        str(existing.get("macos_execution_mode") or "local"),
        existing.get("vm_provider"),
    )
    target_key = _build_target_key(resolved_mode, resolved_provider, resolved_target, resolved_os_version)
    resolved_fp = (
        environment_fingerprint
        or (existing.get("environment_fingerprint") if mode is None and os_version is None and vm_provider is None and vm_target is None else None)
        or target_key
    )

    existing_targets = existing.get("targets")
    targets: dict[str, Any] = dict(existing_targets) if isinstance(existing_targets, dict) else {}
    prev_target = targets.get(target_key) if isinstance(targets.get(target_key), dict) else {}
    scope_migrated = bool(
        resolved_mode == "isolated-vm"
        and existing
        and prev_scope != provider_scope
        and target_key not in targets
    )
    resolved_doctor_status = (
        last_doctor_status
        if last_doctor_status is not None
        else (None if scope_migrated else prev_target.get("last_doctor_status"))
    )
    if last_doctor_status is not None:
        migration_recheck_required = False
    elif scope_migrated:
        migration_recheck_required = True
    else:
        migration_recheck_required = bool(prev_target.get("migration_recheck_required", False))

    targets[target_key] = {
        "macos_execution_mode": resolved_mode,
        "provider_scope": provider_scope,
        "vm_provider": resolved_provider,
        "vm_target": resolved_target,
        "os_version": resolved_os_version,
        "environment_fingerprint": resolved_fp,
        "last_doctor_status": resolved_doctor_status,
        "migration_recheck_required": migration_recheck_required,
        "updated_at_utc": now_utc,
    }

    payload: dict[str, Any] = dict(existing)
    payload.update(
        {
            "macos_execution_mode": resolved_mode,
            "provider_scope": provider_scope,
            "vm_provider": resolved_provider,
            "vm_target": resolved_target,
            "os_version": resolved_os_version,
            "environment_fingerprint": resolved_fp,
            "last_doctor_status": resolved_doctor_status,
            "migration_recheck_required": migration_recheck_required,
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


def _extract_os_version_tuple(raw: Any) -> tuple[int, ...]:
    if raw is None:
        return (0, 0, 0)
    m = re.search(r"(\d+(?:\.\d+)*)", str(raw))
    if not m:
        return (0, 0, 0)
    nums = [int(part) for part in m.group(1).split(".")]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _extract_raw_os_parts(raw: Any) -> tuple[int, ...]:
    if raw is None:
        return ()
    m = re.search(r"(\d+(?:\.\d+)*)", str(raw))
    if not m:
        return ()
    return tuple(int(part) for part in m.group(1).split("."))


def _matches_required_os(candidate_os: Any, required_os: str) -> bool:
    req_norm = required_os.strip().lower()
    cand_norm = str(candidate_os or "").strip().lower()
    if not req_norm:
        return True
    if cand_norm == req_norm:
        return True
    req_parts = _extract_raw_os_parts(req_norm)
    cand_parts = _extract_raw_os_parts(cand_norm)
    if req_parts and cand_parts:
        return len(cand_parts) >= len(req_parts) and cand_parts[: len(req_parts)] == req_parts
    return req_norm in cand_norm


def _parse_utc_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _node_revision(node: dict[str, Any]) -> str | None:
    for key in ("evidence_id", "evidenceId", "raw_sha256", "rawSha256", "sha256", "revision", "version"):
        val = node.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def audit_cluster_sync(
    catalog: dict[str, Any] | list[dict[str, Any]],
    image: str | None = None,
    stale_hours: float = 24.0,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Audit multi-node cluster image sync parity, flag lagging/stale hosts, and filter eligible lease hosts."""
    ref_now = _parse_utc_timestamp(now_utc) if now_utc else datetime.now(timezone.utc)
    if ref_now is None:
        ref_now = datetime.now(timezone.utc)

    top_instances: dict[str, dict[str, Any]] = {}
    image_specs: list[dict[str, Any]] = []

    if isinstance(catalog, dict):
        raw_top = catalog.get("instances")
        if isinstance(raw_top, list):
            for item in raw_top:
                if isinstance(item, dict):
                    name = str(item.get("instance") or item.get("host") or item.get("name") or "").strip()
                    if name:
                        top_instances[name] = dict(item)

        if isinstance(catalog.get("images"), list):
            for entry in catalog["images"]:
                if isinstance(entry, dict):
                    image_specs.append(dict(entry))
        elif isinstance(catalog.get("applications"), list):
            by_img: dict[str, dict[str, Any]] = {}
            for app in catalog["applications"]:
                if not isinstance(app, dict):
                    continue
                for inst in app.get("installations") or []:
                    if not isinstance(inst, dict):
                        continue
                    img_name = str(inst.get("image") or inst.get("name") or "").strip()
                    if not img_name:
                        continue
                    bucket = by_img.setdefault(img_name, {"image": img_name, "nodes": []})
                    inst_ver = inst.get("version")
                    for n in inst.get("instances") or []:
                        if not isinstance(n, dict):
                            continue
                        merged = dict(n)
                        if inst_ver is not None and "version" not in merged:
                            merged["version"] = inst_ver
                        bucket["nodes"].append(merged)
            image_specs.extend(by_img.values())
        elif any(k in catalog for k in ("image", "nodes", "instances")):
            image_specs.append(dict(catalog))
    elif isinstance(catalog, list):
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in catalog:
            if not isinstance(item, dict):
                continue
            img_name = str(item.get("image") or item.get("line") or "default").strip()
            grouped.setdefault(img_name, []).append(dict(item))
        for img_name, nodes in grouped.items():
            image_specs.append({"image": img_name, "nodes": nodes})
    else:
        raise ValueError("catalog must be a dict or list of node dicts")

    img_filter = image.strip() if isinstance(image, str) and image.strip() else None
    audited_images: list[dict[str, Any]] = []
    all_alerts: list[str] = []

    for spec in image_specs:
        img_name = str(spec.get("image") or spec.get("line") or spec.get("name") or "default").strip()
        if img_filter and img_name != img_filter:
            continue

        raw_nodes = spec.get("nodes")
        if not isinstance(raw_nodes, list):
            raw_nodes = spec.get("instances") if isinstance(spec.get("instances"), list) else []

        node_map: dict[str, dict[str, Any]] = {}
        for inst_name, base_info in top_instances.items():
            rec = dict(base_info)
            rec["instance"] = inst_name
            rec.setdefault("_from_image_list", False)
            node_map[inst_name] = rec

        for n in raw_nodes:
            if not isinstance(n, dict):
                continue
            inst_name = str(n.get("instance") or n.get("host") or n.get("name") or "").strip()
            if not inst_name:
                continue
            rec = dict(top_instances.get(inst_name) or {})
            rec.update(n)
            rec["instance"] = inst_name
            rec["_from_image_list"] = True
            node_map[inst_name] = rec

        target_gen = spec.get("target_generation")
        explicit_rev = (
            spec.get("expected_evidence_id")
            or spec.get("expected_sha256")
            or spec.get("target_version")
        )
        explicit_rev_str = str(explicit_rev).strip() if explicit_rev is not None and str(explicit_rev).strip() else None

        reachable_present = [
            rec
            for rec in node_map.values()
            if rec.get("reachable", True) is not False
            and str(rec.get("status") or "").lower() != "unreachable"
            and rec.get("present", True) is not False
            and (rec.get("_from_image_list", True) or rec.get("present") is True)
        ]

        if target_gen is None:
            gens = [
                int(rec["generation"])
                for rec in reachable_present
                if rec.get("generation") is not None and not isinstance(rec.get("generation"), bool)
            ]
            target_gen = max(gens) if gens else None
        else:
            target_gen = int(target_gen)

        target_rev = explicit_rev_str
        if target_rev is None and reachable_present:
            top_nodes = [
                rec
                for rec in reachable_present
                if target_gen is None or rec.get("generation") == target_gen
            ]
            revs = [r for r in (_node_revision(rec) for rec in top_nodes) if r]
            if revs:
                target_rev = max(set(revs), key=lambda r: (revs.count(r), r))

        ref_timestamps = [
            ts
            for ts in (
                _parse_utc_timestamp(
                    rec.get("collected_at") or rec.get("collectedAt") or rec.get("updated_at")
                )
                for rec in reachable_present
                if (target_gen is None or rec.get("generation") == target_gen)
            )
            if ts is not None
        ]
        compare_now = ref_now or (max(ref_timestamps) if ref_timestamps else None)

        evaluated_nodes: list[dict[str, Any]] = []
        eligible: list[str] = []
        lagging: list[str] = []
        missing: list[str] = []
        unreachable: list[str] = []
        img_alerts: list[str] = []

        for inst_name, rec in node_map.items():
            is_reachable = (
                rec.get("reachable", True) is not False
                and str(rec.get("status") or "").lower() != "unreachable"
            )
            is_present = bool(
                rec.get("present", True) is not False
                and (rec.get("_from_image_list", True) or rec.get("present") is True)
            )
            node_gen_raw = rec.get("generation")
            node_gen = int(node_gen_raw) if node_gen_raw is not None and not isinstance(node_gen_raw, bool) else None
            node_rev = _node_revision(rec)

            explicit_lag = rec.get("lag_hours") if rec.get("lag_hours") is not None else rec.get("lag_age_hours")
            lag_age_hours: float | None = None
            if explicit_lag is not None:
                lag_age_hours = max(0.0, round(float(explicit_lag), 2))
            else:
                node_ts = _parse_utc_timestamp(
                    rec.get("updated_at")
                    or rec.get("collected_at")
                    or rec.get("collectedAt")
                    or rec.get("last_synced_at")
                )
                if node_ts is not None and compare_now is not None:
                    lag_age_hours = max(0.0, round((compare_now - node_ts).total_seconds() / 3600.0, 2))

            if not is_reachable:
                sync_status = "unreachable"
                unreachable.append(inst_name)
            elif not is_present:
                sync_status = "missing"
                missing.append(inst_name)
            else:
                gen_lag = target_gen is not None and (node_gen is None or node_gen < int(target_gen))
                rev_lag = target_rev is not None and node_rev is not None and node_rev != target_rev
                rev_missing = target_rev is not None and node_rev is None
                explicit_unsynced = rec.get("synced") is False or str(rec.get("sync_status") or "").lower() in ("lagging", "stale")
                if gen_lag or rev_lag or rev_missing or explicit_unsynced:
                    sync_status = "lagging"
                    lagging.append(inst_name)
                else:
                    sync_status = "synced"
                    eligible.append(inst_name)

            is_stale = bool(
                sync_status != "synced"
                and lag_age_hours is not None
                and lag_age_hours >= float(stale_hours)
            )

            evaluated_nodes.append(
                {
                    "instance": inst_name,
                    "reachable": is_reachable,
                    "generation": node_gen,
                    "revision": node_rev,
                    "sync_status": sync_status,
                    "lag_age_hours": lag_age_hours,
                    "stale": is_stale,
                }
            )

        out_of_sync_parts: list[str] = []
        if lagging:
            out_of_sync_parts.append(f"lagging={','.join(lagging)}")
        if missing:
            out_of_sync_parts.append(f"missing={','.join(missing)}")
        if unreachable:
            out_of_sync_parts.append(f"unreachable={','.join(unreachable)}")
        if out_of_sync_parts:
            msg = (
                f"[DRIFT] {img_name} has out-of-sync nodes ({'; '.join(out_of_sync_parts)}). "
                "Complete image sync on lagging nodes before opening general cluster scheduling."
            )
            img_alerts.append(msg)
            all_alerts.append(msg)

        for ev_node in evaluated_nodes:
            if ev_node["stale"]:
                s_msg = (
                    f"[STALE] {img_name} node {ev_node['instance']} has lagged for "
                    f"{ev_node['lag_age_hours']}h (>= {float(stale_hours)}h)."
                )
                img_alerts.append(s_msg)
                all_alerts.append(s_msg)

        total_nodes = len(evaluated_nodes)
        synced_count = len(eligible)
        fully_synced = bool(total_nodes > 0 and synced_count == total_nodes)
        audited_images.append(
            {
                "image": img_name,
                "target_generation": target_gen,
                "target_revision": target_rev,
                "synced_nodes": synced_count,
                "total_nodes": total_nodes,
                "fully_synced": fully_synced,
                "eligible_lease_instances": eligible,
                "lagging_nodes": lagging,
                "missing_nodes": missing,
                "unreachable_nodes": unreachable,
                "alerts": img_alerts,
                "nodes": evaluated_nodes,
            }
        )

    if audited_images:
        eligible_sets = [set(img["eligible_lease_instances"]) for img in audited_images]
        common_eligible = [
            inst
            for inst in audited_images[0]["eligible_lease_instances"]
            if all(inst in s for s in eligible_sets)
        ]
    else:
        common_eligible = []

    return {
        "image_count": len(audited_images),
        "stale_hours": float(stale_hours),
        "fully_synced": bool(audited_images) and all(img["fully_synced"] for img in audited_images),
        "eligible_lease_instances": common_eligible,
        "lagging_nodes": sorted({n for img in audited_images for n in img["lagging_nodes"]}),
        "missing_nodes": sorted({n for img in audited_images for n in img["missing_nodes"]}),
        "unreachable_nodes": sorted({n for img in audited_images for n in img["unreachable_nodes"]}),
        "alerts": all_alerts,
        "images": audited_images,
    }


def format_cluster_sync_table(report: dict[str, Any]) -> str:
    """Format `audit_cluster_sync` output as an ASCII status table with alerts and lease hosts."""
    rows: list[tuple[str, str, str, str, str, str]] = [
        ("IMAGE", "INSTANCE", "GENERATION", "REVISION", "SYNC_STATUS", "STALE")
    ]
    for img in report.get("images") or []:
        img_name = str(img.get("image") or "")
        for node in img.get("nodes") or []:
            stale_str = (
                f"yes ({node.get('lag_age_hours')}h)"
                if node.get("stale")
                else "no"
            )
            gen_str = str(node.get("generation")) if node.get("generation") is not None else "-"
            rev_str = str(node.get("revision") or "-")
            rows.append(
                (
                    img_name,
                    str(node.get("instance") or ""),
                    gen_str,
                    rev_str,
                    str(node.get("sync_status") or ""),
                    stale_str,
                )
            )
    widths = [max(len(r[col]) for r in rows) for col in range(6)]
    lines = ["  ".join(r[col].ljust(widths[col]) for col in range(6)).rstrip() for r in rows]
    eligible = report.get("eligible_lease_instances") or []
    lines.append("")
    lines.append("ELIGIBLE_LEASE_INSTANCES: " + (", ".join(eligible) if eligible else "none"))
    alerts = report.get("alerts") or []
    lines.append("ALERTS:")
    if alerts:
        for alert in alerts:
            lines.append(f"- {alert}")
    else:
        lines.append("- none")
    return "\n".join(lines)


def rank_cluster_images(
    candidates: list[dict[str, Any]] | dict[str, Any],
    required_os: str | None = None,
) -> list[dict[str, Any]]:
    """Rank cluster VM image candidates by OS match, node sync completeness, OS version, and capacity."""
    if isinstance(candidates, dict):
        raw_items = candidates.get("images")
        if raw_items is None:
            raw_items = []
    else:
        raw_items = candidates

    if not isinstance(raw_items, list):
        raise ValueError("candidates must be a list of image dicts or a dict containing an 'images' list.")

    req_clean = required_os.strip() if isinstance(required_os, str) and required_os.strip() else None

    scored: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"Candidate at index {idx} must be a dict, got {type(item).__name__}")
        entry = dict(item)
        if ("nodes" in entry or "instances" in entry) and (
            entry.get("synced_nodes") is None or entry.get("total_nodes") is None
        ):
            sync_audit = audit_cluster_sync(entry)
            if sync_audit["images"]:
                img_audit = sync_audit["images"][0]
                entry["synced_nodes"] = img_audit["synced_nodes"]
                entry["total_nodes"] = img_audit["total_nodes"]
                entry["eligible_lease_instances"] = img_audit["eligible_lease_instances"]
                entry["lagging_nodes"] = img_audit["lagging_nodes"]
                entry["sync_alerts"] = img_audit["alerts"]

        os_raw = (
            entry.get("os_version")
            or entry.get("macos_version")
            or entry.get("os")
            or entry.get("image")
            or entry.get("name")
        )
        os_tuple = _extract_os_version_tuple(os_raw)
        os_match = _matches_required_os(os_raw, req_clean) if req_clean else True

        synced_nodes = int(entry.get("synced_nodes") or 0)
        total_nodes = int(entry.get("total_nodes") or 0)
        fully_synced = bool(total_nodes > 0 and synced_nodes == total_nodes)
        if "synced_ratio" in entry and entry["synced_ratio"] is not None:
            synced_ratio = float(entry["synced_ratio"])
        else:
            synced_ratio = (synced_nodes / total_nodes) if total_nodes > 0 else 0.0
        acquirable = int(entry.get("acquirable") or 0)

        os_label = str(os_raw or "unknown")
        if req_clean:
            os_desc = (
                f"matches required_os={req_clean}"
                if os_match
                else f"os_mismatch(required={req_clean}, got={os_label})"
            )
        else:
            os_desc = f"os={os_label}"
        sync_desc = (
            f"full_sync({synced_nodes}/{total_nodes})"
            if fully_synced
            else f"partial_sync({synced_nodes}/{total_nodes}, ratio={synced_ratio:.2f})"
        )
        entry["os_match"] = os_match
        entry["fully_synced"] = fully_synced
        entry["synced_ratio"] = synced_ratio
        entry["rank_reason"] = f"{os_desc}; {sync_desc}; acquirable={acquirable}"

        sort_key = (
            1 if os_match else 0,
            1 if fully_synced else 0,
            synced_ratio,
            os_tuple,
            acquirable,
            -idx,
        )
        scored.append((sort_key, entry))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    ranked: list[dict[str, Any]] = []
    for rank_idx, (_, entry) in enumerate(scored, start=1):
        entry["rank"] = rank_idx
        ranked.append(entry)
    return ranked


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
    """
    Record one macOS UI test case into `<run_dir>/cases/<case_id>/` strictly
    using the signed `AutoRefineMacRecorder.app` (`native-sck`), injecting
    `AutoRefineMacContinuityProbe.dylib` and registering `run_manifest.json`.
    """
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
            [
                "open",
                "-n",
                "-g",
                resolved_app,
                "--args",
                "--output",
                video_path,
                "--control-socket",
                sock_path,
            ],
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
                f"{NATIVE_RECORDER_BACKEND} failed to start capture: "
                f"{ack_payload.get('message', 'unknown error')}"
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

        t_before_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        try:
            assert conn is not None
            conn.sendall(b"stop\n")
            stop_payload = _recv_json_line(
                conn,
                rx_buf,
                time.monotonic() + 15.0,
                "recording_stopped confirmation",
            )
        except (TimeoutError, socket.timeout, EOFError, ValueError, OSError) as exc:
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} failed on stop ({type(exc).__name__}: {exc})"
            ) from exc
        t_after_stop = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        stop_completed = True
        recorder_notes["stop"] = stop_payload

        if stop_payload.get("event") != "recording_stopped" or stop_payload.get("ok") is not True:
            raise RuntimeError(
                f"{NATIVE_RECORDER_BACKEND} failed finalizing {video_path}: {stop_payload!r}"
            )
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
        "recorder_app": resolved_app,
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
    p_init.add_argument("--project-config", default=None, help="Optional path to .auto-refine/config.json.")
    p_init.add_argument("--task", required=True, help="Task name slug source.")
    p_init.add_argument("--product", default=None, help="Product or target name (defaults from .auto-refine/config.json).")
    p_init.add_argument("--platform", default=None, help="Target platform (defaults from .auto-refine/config.json).")
    p_init.add_argument("--tz", default="UTC", help="Timezone for session ID timestamp (default: UTC).")
    p_init.add_argument("--device", default="", help="Optional host/VM device label.")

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
        help="Seconds to wait for AutoRefineMacRecorder.app Frame-0 startup handshake (default: 15.0).",
    )
    p_rec.add_argument(
        "--recorder-app",
        default=None,
        help=f"Optional override path to signed AutoRefineMacRecorder.app (env: {RECORDER_APP_ENV}).",
    )
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Target command prefixed with `--`.")

    p_doc = sub.add_parser("doctor", help="Run strict read-only macOS recorder & session readiness check.")
    p_doc.add_argument("--recorder-app", default=None, help="Optional override path to AutoRefineMacRecorder.app.")
    p_doc.add_argument(
        "--require-release-signature",
        action="store_true",
        help="Require notarization + Gatekeeper spctl pass in addition to valid non-cdhash signature.",
    )
    p_doc.add_argument(
        "--smoke-timeout-sec",
        type=float,
        default=2.5,
        help="Seconds to wait for non-blocking 1-frame capture verification (default: 2.5).",
    )
    p_doc.add_argument(
        "--check-update",
        action="store_true",
        help="Include a non-blocking latest-release check without changing doctor exit codes.",
    )
    p_doc.add_argument(
        "--check-probe-compat",
        action="store_true",
        help="Check clang availability, SIP status, and optional target app probe injection compatibility.",
    )
    p_doc.add_argument(
        "--target-app",
        default=None,
        help="Optional target .app path inspected when --check-probe-compat is enabled.",
    )

    p_inst = sub.add_parser(
        "install-recorder",
        help="Download or import signed AutoRefineMacRecorder.app to standard Application Support directory.",
    )
    p_inst.add_argument("--app-path", default=None, help="Target .app install path.")
    p_inst.add_argument("--from-archive", default=None, help="Install from a local signed release zip archive.")
    p_inst.add_argument("--from-app", default=None, help="Install from an existing local signed .app directory.")
    p_inst.add_argument("--release-url", default=None, help="Override GitHub Releases zip URL.")
    p_inst.add_argument("--sha256", default=None, help="Expected hex SHA-256 digest of archive.")
    p_inst.add_argument("--sha256-url", default=None, help="Override SHA256SUMS URL.")
    p_inst.add_argument(
        "--allow-dev-signed",
        action="store_true",
        help="Allow local Apple Development builds without notarization/spctl distribution check.",
    )
    p_inst.add_argument(
        "--remove-legacy-applications",
        action="store_true",
        help="Remove legacy /Applications/AutoRefineMacRecorder.app copy if present.",
    )

    p_uninst = sub.add_parser(
        "uninstall-recorder",
        help="Stop AutoRefineMacRecorder processes and remove recorder bundle, cache, and optional config.",
    )
    p_uninst.add_argument("--app-path", default=None, help="Override recorder .app path.")
    p_uninst.add_argument("--config", default=None, help=f"Override config path (env: {LOCAL_ENV_CONFIG_ENV}).")
    p_uninst.add_argument("--cache-dir", default=None, help="Override probe/recorder cache directory.")
    p_uninst.add_argument("--purge-config", action="store_true", help="Also remove macos-env.json.")
    p_uninst.add_argument("--dry-run", action="store_true", help="Preview removals without modifying disk or processes.")

    p_upd = sub.add_parser(
        "check-update",
        help="Perform a non-blocking check for newer AutoRefineMacRecorder releases.",
    )
    p_upd.add_argument("--recorder-app", default=None, help="Optional override path to AutoRefineMacRecorder.app.")
    p_upd.add_argument("--timeout-sec", type=float, default=3.0, help="HTTP timeout in seconds (default: 3.0).")

    p_compat = sub.add_parser(
        "check-probe-compat",
        help="Check clang, SIP status, and optional target app Hardened Runtime compatibility for probe injection.",
    )
    p_compat.add_argument("--target-app", default=None, help="Optional path to target .app bundle.")

    p_rank = sub.add_parser(
        "rank-images",
        help="Rank cluster VM image candidates by OS match, node sync completeness, OS version, and capacity.",
    )
    p_rank.add_argument("--input", required=True, help="Path to JSON file or '-' for stdin.")
    p_rank.add_argument("--required-os", default=None, help="Optional required macOS version label.")

    p_sync = sub.add_parser(
        "audit-cluster-sync",
        help="Audit multi-node cluster image sync parity, stale lag alerts, and eligible lease instances.",
    )
    p_sync.add_argument("--input", required=True, help="Path to cluster catalog/node JSON file or '-' for stdin.")
    p_sync.add_argument("--image", default=None, help="Optional single image/line filter.")
    p_sync.add_argument("--stale-hours", type=float, default=24.0, help="Lag threshold in hours to emit stale alert.")
    p_sync.add_argument("--format", choices=["json", "table"], default="json", help="Output format (default: json).")
    p_sync.add_argument("--now", default=None, help="Optional ISO-8601 UTC timestamp for deterministic staleness checks.")
    p_sync.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 when any audited image has lagging, missing, or unreachable nodes.",
    )

    p_req = sub.add_parser(
        "request-permission",
        help="Register AutoRefineMacRecorder.app in Screen Recording settings and open Privacy settings.",
    )
    p_req.add_argument("--recorder-app", default=None, help="Optional override path to AutoRefineMacRecorder.app.")
    p_req.add_argument("--no-open-settings", action="store_true", help="Do not launch System Settings GUI pane.")

    p_env = sub.add_parser(
        "env-config",
        help="Read or write machine-local macOS execution topology outside shared repo configs.",
    )
    p_env.add_argument("--config", default=None, help=f"Optional override config path (env: {LOCAL_ENV_CONFIG_ENV}).")
    p_env.add_argument("--show", action="store_true", help="Print current machine-local config.")
    p_env.add_argument(
        "--mode",
        choices=["local", "isolated-vm", "physical-mac"],
        default=None,
        help="Set macOS execution topology mode.",
    )
    p_env.add_argument("--provider", default=None, help="Optional VM/orchestrator provider name.")
    p_env.add_argument("--target", default=None, help="Optional VM/image/host target identifier.")
    p_env.add_argument("--os-version", default=None, help="Optional macOS version label (e.g. macos26, macos27).")
    p_env.add_argument("--doctor-status", default=None, help="Optional last doctor status for this target entry.")
    p_env_decline = p_env.add_mutually_exclusive_group()
    p_env_decline.add_argument(
        "--decline-vm",
        action="store_true",
        help="Persist declined_vm_recommendation=true so VM prompts are not repeated.",
    )
    p_env_decline.add_argument(
        "--clear-vm-decline",
        action="store_true",
        help="Clear declined_vm_recommendation back to false.",
    )

    args = parser.parse_args()
    if args.cmd == "init-session":
        proj_cfg = record_ios_probe.load_project_config_defaults(args.project_config)
        product = args.product or proj_cfg.get("app_name")
        platform = args.platform or proj_cfg.get("platform") or "macos"
        device = args.device
        if not device:
            td = proj_cfg.get("target_devices")
            if isinstance(td, list) and td:
                device = str(td[0])
            else:
                device = "pilot-macos27"
        if not product:
            parser.error("init-session requires --product (or app_name in .auto-refine/config.json).")
        manifest = record_ios_probe.init_session_and_run(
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

    if args.cmd == "doctor":
        report = run_doctor(
            recorder_app=args.recorder_app,
            require_release_signature=args.require_release_signature,
            smoke_timeout_sec=args.smoke_timeout_sec,
            check_update=args.check_update,
            check_probe_compat=args.check_probe_compat,
            target_app=args.target_app,
        )
        print(json.dumps(report, indent=2))
        return int(report["exit_code"])

    if args.cmd == "install-recorder":
        info = install_recorder_app(
            app_path=args.app_path,
            from_archive=args.from_archive,
            from_app=args.from_app,
            release_url=args.release_url,
            sha256=args.sha256,
            sha256_url=args.sha256_url,
            allow_dev_signed=args.allow_dev_signed,
            remove_legacy_applications=args.remove_legacy_applications,
        )
        print(json.dumps(info, indent=2))
        return 0

    if args.cmd == "uninstall-recorder":
        info = uninstall_recorder_app(
            app_path=args.app_path,
            config_path=args.config,
            cache_dir=args.cache_dir,
            purge_config=args.purge_config,
            dry_run=args.dry_run,
        )
        print(json.dumps(info, indent=2))
        return 0

    if args.cmd == "check-update":
        info = check_recorder_update(
            app_path=args.recorder_app,
            timeout_sec=args.timeout_sec,
        )
        print(json.dumps(info, indent=2))
        return 0

    if args.cmd == "check-probe-compat":
        info = check_probe_compatibility(target_app=args.target_app)
        print(json.dumps(info, indent=2))
        return 0 if info["compatible"] else EXIT_PROBE_COMPAT

    if args.cmd == "rank-images":
        if args.input == "-":
            raw_json = sys.stdin.read()
        else:
            with open(args.input, "r", encoding="utf-8") as fh:
                raw_json = fh.read()
        candidates = json.loads(raw_json)
        ranked = rank_cluster_images(candidates, required_os=args.required_os)
        print(
            json.dumps(
                {
                    "required_os": args.required_os,
                    "count": len(ranked),
                    "images": ranked,
                },
                indent=2,
            )
        )
        return 0

    if args.cmd == "audit-cluster-sync":
        if args.input == "-":
            raw_json = sys.stdin.read()
        else:
            with open(args.input, "r", encoding="utf-8") as fh:
                raw_json = fh.read()
        catalog = json.loads(raw_json)
        sync_report = audit_cluster_sync(
            catalog,
            image=args.image,
            stale_hours=args.stale_hours,
            now_utc=args.now,
        )
        if args.format == "table":
            print(format_cluster_sync_table(sync_report))
        else:
            print(json.dumps(sync_report, indent=2))
        if args.strict and not sync_report["fully_synced"]:
            return 1
        return 0

    if args.cmd == "request-permission":
        info = request_screen_capture_permission(
            recorder_app=args.recorder_app,
            open_settings=not args.no_open_settings,
        )
        print(json.dumps(info, indent=2))
        return 0 if info["granted"] else EXIT_PERMISSION_OR_CONSENT

    if args.cmd == "env-config":
        if any(
            (
                args.mode is not None,
                args.decline_vm,
                args.clear_vm_decline,
                args.os_version is not None,
                args.provider is not None,
                args.target is not None,
                args.doctor_status is not None,
            )
        ):
            out = save_local_env_config(
                mode=args.mode,
                vm_provider=args.provider,
                vm_target=args.target,
                config_path=args.config,
                os_version=args.os_version,
                decline_vm=args.decline_vm,
                clear_vm_decline=args.clear_vm_decline,
                last_doctor_status=args.doctor_status,
            )
        else:
            out = {
                "config_path": resolve_local_env_config_path(args.config),
                "config": load_local_env_config(args.config),
            }
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "record-case":
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("record-case requires a target command after `--`.")
        # Test-time work runs through the machine-local `test` queue (AR-14).
        import work_queue  # noqa: E402
        work_queue.ensure_queued(label=f"record_macos_probe record-case {args.case_id}")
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
            recorder_app=args.recorder_app,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
