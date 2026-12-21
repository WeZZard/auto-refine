"""macOS desktop session, ScreenCaptureKit permission/smoke checks, probe compatibility, and doctor."""

from __future__ import annotations

import getpass
import json
import os
import plistlib
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from _autorefine.capture.macos_signature import (
    DEFAULT_RECORDER_BUNDLE_ID,
    EXIT_DESKTOP_SESSION_LOCKED,
    EXIT_DUPLICATE_LEGACY_APP,
    EXIT_MULTIMEDIA_TOOLS_MISSING,
    EXIT_PERMISSION_OR_CONSENT,
    EXIT_PROBE_COMPAT,
    EXIT_READY,
    EXIT_RECORDER_MISSING,
    EXIT_SIGNATURE_OR_QUARANTINE,
    LEGACY_APPLICATIONS_APP_PATH,
    VM_IMAGE_CAPTURE_BEHAVIOR_NOTICE,
    check_recorder_update,
    read_bundle_id_from_app,
    resolve_expected_recorder_app_path,
    resolve_recorder_app_path,
    verify_recorder_app_signature,
)
from _autorefine.capture.queue_store import host_machine_id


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
