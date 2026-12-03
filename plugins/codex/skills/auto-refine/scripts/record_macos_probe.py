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
RELEASE_URL_ENV = "AUTO_REFINE_MAC_RECORDER_URL"
RELEASE_SHA256SUMS_URL_ENV = "AUTO_REFINE_MAC_RECORDER_SHA256SUMS_URL"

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


def run_doctor(
    recorder_app: str | None = None,
    require_release_signature: bool = False,
    smoke_timeout_sec: float = 2.5,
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

    def _finish(status: str, exit_code: int, remediation: str) -> dict[str, Any]:
        final_remediation = remediation
        if vm_notice and exit_code == EXIT_PERMISSION_OR_CONSENT:
            final_remediation = (
                f"{remediation} VM image note: {vm_notice}" if remediation else vm_notice
            )
        return {
            "status": status,
            "exit_code": exit_code,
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


def save_local_env_config(
    mode: str,
    vm_provider: str | None = None,
    vm_target: str | None = None,
    environment_fingerprint: str | None = None,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Persist machine-local macOS execution topology preferences outside the project repo."""
    if mode not in ("local", "isolated-vm", "physical-mac"):
        raise ValueError(f"Unsupported macOS execution mode: {mode!r}")
    path = resolve_local_env_config_path(config_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload: dict[str, Any] = {
        "macos_execution_mode": mode,
        "vm_provider": vm_provider,
        "vm_target": vm_target,
        "environment_fingerprint": environment_fingerprint or f"{mode}:{vm_provider or ''}:{vm_target or ''}",
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    return {"config_path": path, **payload}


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

    if args.cmd == "doctor":
        report = run_doctor(
            recorder_app=args.recorder_app,
            require_release_signature=args.require_release_signature,
            smoke_timeout_sec=args.smoke_timeout_sec,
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

    if args.cmd == "request-permission":
        info = request_screen_capture_permission(
            recorder_app=args.recorder_app,
            open_settings=not args.no_open_settings,
        )
        print(json.dumps(info, indent=2))
        return 0 if info["granted"] else EXIT_PERMISSION_OR_CONSENT

    if args.cmd == "env-config":
        if args.mode:
            out = save_local_env_config(
                mode=args.mode,
                vm_provider=args.provider,
                vm_target=args.target,
                config_path=args.config,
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
