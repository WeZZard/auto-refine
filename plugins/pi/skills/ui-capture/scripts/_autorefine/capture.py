"""Probe builds, diagnostics, recorder setup and synchronized capture for iOS, iPadOS and macOS apps (Layer 1)."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import plistlib
import posixpath
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable

from _autorefine.slicer import RunManifestStore, read_probe_events
from _autorefine.work_queue import ensure_queued, host_machine_id
from _autorefine.primitives import (
    add_command, allocate_session_and_run, assert_within_real_root, load_json, save_json, sha256_bytes, sha256_file,
    sha256_text, slugify, utc_now_iso,
)

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SKILL_ROOT = os.path.abspath(os.path.join(SCRIPTS_DIR, ".."))
DEFAULT_IOS_PROBE_SOURCE = os.path.join(SKILL_ROOT, "probes", "ios", "AutoRefineContinuityProbe.m")
DEFAULT_MACOS_PROBE_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacContinuityProbe.m")
DEFAULT_RECORDER_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacRecorder.m")

EXIT_IOS_READY = 0
EXIT_IOS_MISSING_XCODE = 11
EXIT_IOS_MISSING_MEDIA_TOOLS = 12
EXIT_IOS_MISSING_RUNTIME_OR_DEVICE = 16
EXIT_IOS_MISSING_CLANG = 17

NATIVE_RECORDER_BACKEND = "native-sck"
DEFAULT_RECORDER_APP_PATH = os.path.join("~", "Library", "Application Support", "AutoRefine", "AutoRefineMacRecorder.app")
LEGACY_APPLICATIONS_APP_PATH = "/Applications/AutoRefineMacRecorder.app"
DEFAULT_RECORDER_BUNDLE_ID = "com.wezzard-design.auto-refine.mac.recorder"
RECORDER_APP_ENV = "AUTO_REFINE_MAC_RECORDER_APP"
RECORDER_BUNDLE_ID_ENV = "AUTO_REFINE_MAC_RECORDER_BUNDLE_ID"
SIGN_IDENTITY_ENV = "AUTO_REFINE_MAC_SIGN_IDENTITY"
NOTARY_PROFILE_ENV = "AUTO_REFINE_MAC_NOTARY_PROFILE"
NOTARY_KEYCHAIN_ENV = "AUTO_REFINE_MAC_NOTARY_KEYCHAIN"

DEFAULT_RELEASE_ARCHIVE_URL = (
    "https://github.com/WeZZard/auto-refine/releases/latest/download/AutoRefineMacRecorder-macos-arm64.zip"
)
DEFAULT_RELEASE_SHA256SUMS_URL = "https://github.com/WeZZard/auto-refine/releases/latest/download/SHA256SUMS"
DEFAULT_RELEASE_API_URL = "https://api.github.com/repos/WeZZard/auto-refine/releases/latest"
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
    "(1) Toggling AutoRefineMacRecorder ON in System Settings > Privacy & Security > Screen & System Audio Recording "
    "only completes step 1 of 2; macOS 15+ does not show its second confirmation dialog "
    '("AutoRefineMacRecorder is requesting to bypass the system private window picker '
    'and directly access your screen and audio") until an actual screen capture runs. Sealing or snapshotting a VM '
    "right after toggling System Settings leaves that second prompt unapproved and blocks clones on first capture—"
    "always run `autorefine.py capture macos doctor`, click Allow on the popup, and re-run `doctor` until it exits 0 "
    "before shutting down and saving the VM image. "
    "(2) On a daily-use personal Mac, routine captures keep advancing macOS's last-used timestamp so users rarely see "
    "the 30-day (2592000 seconds) inactivity reminder again. Saving a VM base image or snapshot freezes that timestamp "
    "on disk, so clones booted more than 30 days after the base image was saved appear idle for >30 days to macOS and "
    "re-display the confirmation dialog unless you boot the writable base image in GUI to click Allow and re-save it "
    "cleanly, or enroll the VM fleet in MDM with Apple's com.apple.applicationaccess `forceBypassScreenCaptureAlert` "
    "restriction enabled."
)

_SEMVER_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
_VALID_MACOS_EXECUTION_MODES = ("local", "isolated-vm", "physical-mac")
_IOS_CLEAN_ENV_PREFIXES = (
    "AUTOREFINE_", "SIMCTL_CHILD_DYLD_INSERT_LIBRARIES", "SIMCTL_CHILD_AUTO_REFINE_", "TEST_RUNNER_AUTO_REFINE_",
)


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _stop_process(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2.0)


def _locate_extracted_app(root_dir: str) -> str:
    direct = os.path.join(root_dir, "AutoRefineMacRecorder.app")
    if os.path.isdir(direct):
        return direct
    for dirpath, dirnames, _ in os.walk(root_dir):
        for dirname in sorted(dirnames):
            cand = os.path.join(dirpath, dirname)
            exec_path = os.path.join(cand, "Contents", "MacOS", "AutoRefineMacRecorder")
            if dirname.endswith(".app") and os.path.isfile(exec_path):
                return cand
    raise FileNotFoundError(f"AutoRefineMacRecorder.app not found in extracted archive under {root_dir}")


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
        with contextlib.suppress(OSError):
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


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class ProbeToolchain:
    """Shared command execution, source discovery, codesign/probe compatibility, compilation, and case lifecycle."""

    @classmethod
    def run_cmd(cls, cmd: list[str], *, timeout: float | None = None) -> tuple[int, str, str]:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
            return res.returncode, (res.stdout or "").strip(), (res.stderr or "").strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 127, "", str(exc)

    @classmethod
    def find_source_file(cls, source_path: str | None, candidates: tuple[str, ...], missing_label: str) -> str:
        if source_path:
            path = os.path.abspath(source_path)
            if not os.path.isfile(path):
                raise FileNotFoundError(f"{missing_label} not found: {path}")
            return path
        for cand in candidates:
            if os.path.isfile(cand):
                return cand
        raise FileNotFoundError(f"Unable to locate {os.path.basename(candidates[0])} under {SKILL_ROOT}")

    @classmethod
    def find_ios_probe_source(cls, source_path: str | None = None) -> str:
        """Resolve the UIKit probe source path from plugin or repo root."""
        candidates = (
            DEFAULT_IOS_PROBE_SOURCE,
            os.path.join(SKILL_ROOT, "core", "probes", "ios", "AutoRefineContinuityProbe.m"),
        )
        return cls.find_source_file(source_path, candidates, "Probe source")

    @classmethod
    def find_macos_probe_source(cls, source_path: str | None = None) -> str:
        """Resolve the Objective-C macOS probe source path from plugin or repo root."""
        candidates = (
            DEFAULT_MACOS_PROBE_SOURCE,
            os.path.join(SKILL_ROOT, "core", "probes", "macos", "AutoRefineMacContinuityProbe.m"),
        )
        return cls.find_source_file(source_path, candidates, "macOS probe source")

    @classmethod
    def find_recorder_source(cls, source_path: str | None = None) -> str:
        """Resolve the macOS ScreenCaptureKit recorder source path."""
        candidates = (
            DEFAULT_RECORDER_SOURCE,
            os.path.join(SKILL_ROOT, "core", "probes", "macos", "AutoRefineMacRecorder.m"),
        )
        return cls.find_source_file(source_path, candidates, "macOS recorder source")

    @classmethod
    def read_app_plist(cls, app_path: str) -> dict[str, Any]:
        plist_path = os.path.join(app_path, "Contents", "Info.plist")
        if not os.path.isfile(plist_path):
            return {}
        with contextlib.suppress(Exception):
            with open(plist_path, "rb") as pfh:
                data = plistlib.load(pfh)
            if isinstance(data, dict):
                return data
        return {}

    @classmethod
    def parse_semver(cls, raw: str | None) -> tuple[tuple[int, ...], int, str] | None:
        if not raw:
            return None
        match = _SEMVER_RE.match(raw.strip())
        if not match:
            return None
        nums = [int(part) for part in match.group(1).split(".")]
        while len(nums) < 3:
            nums.append(0)
        pre = match.group(2)
        return (tuple(nums), 1 if pre is None else 0, pre or "")

    @classmethod
    def designated_requirement_error(cls, req_out: str, bundle_id: str) -> str | None:
        if "cdhash" in req_out.lower():
            return "Designated Requirement contains cdhash (breaks TCC persistence across rebuilds)"
        expected_ident = f'identifier "{bundle_id}"'
        has_anchor = any(marker in req_out for marker in ("anchor apple", "subject.OU", "certificate"))
        if expected_ident not in req_out or not has_anchor:
            return f"Designated Requirement missing expected {expected_ident} or Apple certificate anchor"
        return None

    @classmethod
    def parse_entitlements_output(cls, raw_text: str) -> dict[str, Any]:
        start = raw_text.find("<?xml")
        if start == -1:
            start = raw_text.find("<plist")
        if start != -1:
            end = raw_text.rfind("</plist>")
            snippet = raw_text[start : end + len("</plist>")] if end != -1 else raw_text[start:]
            with contextlib.suppress(Exception):
                data = plistlib.loads(snippet.encode("utf-8"))
                if isinstance(data, dict):
                    return data
        fallback: dict[str, Any] = {}
        for key in ("com.apple.security.cs.disable-library-validation", "com.apple.security.get-task-allow"):
            if re.search(rf"{re.escape(key)}\s*[:=]\s*true", raw_text, re.IGNORECASE):
                fallback[key] = True
        return fallback

    @classmethod
    def check_probe_compatibility(cls, target_app: str | None = None) -> dict[str, Any]:
        """Check compiler availability, SIP status, and optional target app hardened-runtime injection compatibility."""
        rc_cl, out_cl, _ = _run_cmd(["xcrun", "--find", "clang"])
        clang_path = out_cl or None
        clang_available = rc_cl == 0 and bool(clang_path)

        _, out_sip, err_sip = _run_cmd(["csrutil", "status"])
        sip_out = "\n".join(part for part in (out_sip, err_sip) if part).strip()
        sip_lower = sip_out.lower()
        if "disabled" in sip_lower:
            sip_enabled: bool | None = False
        elif "enabled" in sip_lower:
            sip_enabled = True
        else:
            sip_enabled = None

        resolved_target = os.path.abspath(os.path.expanduser(target_app)) if target_app else None
        target_exists = os.path.exists(resolved_target) if resolved_target else None
        hardened_runtime = has_dlv = has_gta = blocks_inj = False
        codesign_issues: list[str] = []

        if resolved_target and target_exists:
            rc_dvv, out_dvv, err_dvv = _run_cmd(["codesign", "-dvv", resolved_target])
            if rc_dvv != 0:
                detail = err_dvv or out_dvv or "unknown error"
                codesign_issues.append(f"`codesign -dvv` failed for '{resolved_target}' (exit {rc_dvv}): {detail}")
            else:
                hardened_runtime = bool(re.search(r"flags=[^\n]*\bruntime\b", f"{out_dvv}\n{err_dvv}", re.IGNORECASE))
                rc_ent, out_ent, err_ent = _run_cmd(["codesign", "-d", "--entitlements", ":-", resolved_target])
                if rc_ent != 0:
                    detail = err_ent or out_ent or "unknown error"
                    codesign_issues.append(
                        f"`codesign -d --entitlements :-` failed for '{resolved_target}' (exit {rc_ent}): {detail}"
                    )
                else:
                    ent = cls.parse_entitlements_output(f"{out_ent}\n{err_ent}")
                    has_dlv = bool(ent.get("com.apple.security.cs.disable-library-validation"))
                    has_gta = bool(ent.get("com.apple.security.get-task-allow"))
                    blocks_inj = bool(hardened_runtime and not (has_dlv or has_gta))

        target_ok = resolved_target is None or (bool(target_exists) and not codesign_issues and not blocks_inj)
        compatible = bool(clang_available and target_ok)

        if compatible:
            recommended_fallback: str | None = None
            guidance = (
                "Probe injection prerequisites are satisfied (clang available; no blocking hardened runtime detected). "
                "Use a compatible debug build or an isolated VM for interactive cases. "
                "Reserve --probe-mode off for visual-only cases."
            )
        else:
            recommended_fallback = "--probe-mode off"
            reasons: list[str] = []
            if not clang_available:
                reasons.append("`xcrun --find clang` did not find a working C/Objective-C compiler")
            if resolved_target is not None and not target_exists:
                reasons.append(f"target app '{resolved_target}' does not exist")
            reasons.extend(codesign_issues)
            if blocks_inj:
                reasons.append(
                    "target app enables Hardened Runtime (`flags=...runtime`) without "
                    "`com.apple.security.cs.disable-library-validation` or `com.apple.security.get-task-allow`"
                )
            reason_text = "; ".join(reasons) if reasons else "probe injection prerequisites not met"
            guidance = (
                f"Probe injection incompatible ({reason_text}). "
                "Try a compatible debug build or an isolated VM. "
                "Reserve --probe-mode off for visual-only cases."
            )

        return {
            "compatible": compatible, "clang_available": clang_available, "clang_path": clang_path,
            "sip_enabled": sip_enabled, "sip_status": sip_out or None, "target_app": resolved_target,
            "target_exists": target_exists, "hardened_runtime": hardened_runtime,
            "has_disable_library_validation": has_dlv, "has_get_task_allow": has_gta,
            "hardened_runtime_blocks_injection": blocks_inj, "codesign_issues": codesign_issues,
            "recommended_fallback": recommended_fallback, "guidance": guidance,
        }

    @classmethod
    def compile_cached_probe(
        cls, *, src: str, out_path: str | None, cache_subdir: str, dylib_name: str,
        sdk: str, arch: str, deployment_target: str, min_flag: str, frameworks: tuple[str, ...], force: bool,
    ) -> dict[str, Any]:
        with open(src, "rb") as fh:
            source = fh.read()
        src_hash = sha256_bytes(source)
        cache_key = f"{sdk}:{arch}:{deployment_target}:{src_hash}"
        # Both probes import shared headers directly. Standalone overrides need only their own hash.
        for name in re.findall(rb'^#import "(\.\./[\w.-]+\.h)"', source, re.MULTILINE):
            header = os.path.join(os.path.dirname(src), os.fsdecode(name))
            if os.path.isfile(header):
                cache_key += f":{sha256_file(header)}"
        if out_path is not None:
            resolved_out = os.path.abspath(out_path)
        else:
            resolved_out = os.path.join(
                os.path.expanduser("~"), ".cache", "auto-refine", cache_subdir, f"{sdk}-{arch}", dylib_name
            )
        stamp_path = resolved_out + ".sha256"

        if not force and os.path.isfile(resolved_out) and os.path.isfile(stamp_path):
            with open(stamp_path, "r", encoding="utf-8") as fh:
                if fh.read().strip() == cache_key:
                    return {
                        "dylib_path": resolved_out, "source_path": src, "sdk": sdk, "arch": arch,
                        "deployment_target": deployment_target, "sha256": src_hash, "cached": True,
                    }

        os.makedirs(os.path.dirname(resolved_out), exist_ok=True)
        sdk_path = subprocess.check_output(["xcrun", "--sdk", sdk, "--show-sdk-path"], text=True).strip()
        fw_flags = [arg for fw in frameworks for arg in ("-framework", fw)]
        tmp_out = f"{resolved_out}.{os.getpid()}.tmp.dylib"
        tmp_stamp = f"{stamp_path}.{os.getpid()}.tmp"
        try:
            subprocess.check_call([
                "xcrun", "clang", "-fobjc-arc", "-dynamiclib", "-Os", "-arch", arch,
                "-isysroot", sdk_path, min_flag, *fw_flags, src, "-o", tmp_out,
            ])
            subprocess.check_call(["codesign", "--force", "--sign", "-", "--timestamp=none", tmp_out])
            os.replace(tmp_out, resolved_out)
            with open(tmp_stamp, "w", encoding="utf-8") as fh:
                fh.write(cache_key + "\n")
            os.replace(tmp_stamp, stamp_path)
        finally:
            for leftover in (tmp_out, tmp_stamp):
                if os.path.lexists(leftover):
                    with contextlib.suppress(OSError):
                        os.remove(leftover)

        return {
            "dylib_path": resolved_out, "source_path": src, "sdk": sdk, "arch": arch,
            "deployment_target": deployment_target, "sha256": src_hash, "cached": False,
        }

    @classmethod
    def init_session_and_run(
        cls, runs_root: str, task: str, product: str, platform: str,
        tz_name: str = "UTC", session_dir: str | None = None, device: str = "",
    ) -> dict[str, Any]:
        """Initialize a session directory (if needed) and allocate its next `run-N` directory."""
        return allocate_session_and_run(
            runs_root=runs_root, task=task, product=product, platform=platform,
            tz_name=tz_name, session_dir=session_dir, device=device,
        )

    @classmethod
    def load_project_config_defaults(
        cls, config_path: str | None = None, start_dir: str | None = None
    ) -> dict[str, Any]:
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
                    return {"config_path": cand, **load_json(cand)}
                except (OSError, ValueError):
                    return {}
        return {}

    @staticmethod
    def probe_requested(
        probe_mode: str, probe_dylib: str | None, auto_build_probe: bool, app_bundle_id: str | None,
    ) -> bool:
        """Validate the app identity before queueing, building or replacing a recording."""
        enabled = probe_mode != "off" and (probe_dylib is not None or auto_build_probe)
        if enabled and not (app_bundle_id or "").strip():
            raise ValueError("Instrumented capture requires --app-bundle-id from the selected build.")
        return enabled

    @classmethod
    def preflight_case_workspace(
        cls, run_dir: str, case_id: str, command: list[str], probe_dylib: str | None,
        auto_build_probe: bool, build_fn: Callable[[], dict[str, Any]],
        *, app_bundle_id: str | None = None, probe_mode: str = "auto",
    ) -> dict[str, Any]:
        """Phase 1 (non-destructive): validate target command, compute case paths, and build probe dylib."""
        if not command:
            raise ValueError("A target command is required after `--`.")
        run_abs = os.path.abspath(run_dir)
        case_slug = slugify(case_id, "case")
        case_dir = os.path.join(run_abs, "cases", case_slug)
        resolved_dylib: str | None = None
        enabled = cls.probe_requested(probe_mode, probe_dylib, auto_build_probe, app_bundle_id)
        if enabled and probe_dylib is not None:
            clean_dylib = str(probe_dylib).strip()
            if not clean_dylib:
                raise ValueError("Explicit --probe-dylib path must be non-empty.")
            resolved_dylib = os.path.abspath(clean_dylib)
            if not os.path.isfile(resolved_dylib) or not os.access(resolved_dylib, os.R_OK):
                raise FileNotFoundError(f"Probe dylib not found or unreadable: {resolved_dylib}")
        elif enabled:
            resolved_dylib = str(build_fn()["dylib_path"])
        return {
            "run_abs": run_abs, "raw_case_id": str(case_id), "case_slug": case_slug, "case_dir": case_dir,
            "video_path": os.path.join(case_dir, "video.mp4"),
            "meta_path": os.path.join(case_dir, "recording_meta.json"),
            "probe_log_path": os.path.join(case_dir, "probe.jsonl"),
            "test_log_path": os.path.join(case_dir, "test.log"),
            "resolved_dylib": resolved_dylib,
            "app_bundle_id": (app_bundle_id or "").strip(),
        }

    @classmethod
    def reset_case_artifacts(cls, ctx: dict[str, Any]) -> None:
        """Phase 2 (destructive): invalidate manifest verification and clear all stale recording/slice artifacts."""
        RunManifestStore(ctx["run_abs"]).invalidate_case_for_rerecording(ctx["case_slug"])
        os.makedirs(ctx["case_dir"], exist_ok=True)
        for stale in (
            ctx["video_path"],
            ctx["meta_path"],
            ctx["probe_log_path"],
            os.path.join(ctx["case_dir"], "settle_check.png"),
            os.path.join(ctx["case_dir"], "input_events.jsonl"),
        ):
            if os.path.exists(stale) or os.path.islink(stale):
                os.remove(stale)
        stale_slices = os.path.join(ctx["run_abs"], "slices", ctx["case_slug"])
        if os.path.isdir(stale_slices):
            shutil.rmtree(stale_slices, ignore_errors=True)

    @classmethod
    def run_case_command(
        cls, command: list[str], env: dict[str, str], test_log_path: str, settle_after_sec: float
    ) -> int:
        proc = subprocess.run(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
        with open(test_log_path, "w", encoding="utf-8") as fh:
            fh.write(proc.stdout or "")
        if settle_after_sec > 0.0:
            time.sleep(settle_after_sec)
        return proc.returncode

    @classmethod
    def finalize_case_recording(
        cls, *, ctx: dict[str, Any], platform: str, udid: str, cmd_rc: int, probe_active: bool, probe_mode: str,
        probe_err_hint: str, rec_meta_fields: dict[str, Any], empty_video_detail: str,
    ) -> dict[str, Any]:
        video_path = ctx["video_path"]
        probe_log_path = ctx["probe_log_path"]
        if not os.path.isfile(video_path) or os.path.getsize(video_path) == 0:
            raise RuntimeError(f"Recorded video is missing or empty ({video_path}); {empty_video_detail}")
        identity = {}
        if probe_active:
            try:
                startup = read_probe_events(probe_log_path, ctx.get("app_bundle_id"))[0]
            except (OSError, ValueError) as exc:
                RunManifestStore(ctx["run_abs"]).record_integrity_check(
                    ctx["case_slug"], failed_reason="probe_identity_unverified",
                )
                raise RuntimeError(
                    f"Cannot verify probe for case '{ctx['case_slug']}' (mode={probe_mode}): {exc} "
                    f"{probe_err_hint} See '{ctx['test_log_path']}'."
                ) from exc
            identity = {"app_bundle_id": ctx["app_bundle_id"], "probe_process": startup["process"]}

        save_json(ctx["meta_path"], {
            "case_id": ctx["case_slug"], "platform": platform, "clock_domain": "CLOCK_UPTIME_RAW",
            "target_fps": 60, "video_file": "video.mp4", "probe_enabled": probe_active,
            "probe_mode": probe_mode, "created_at_utc": utc_now_iso(), **rec_meta_fields, **identity,
        })
        rel_case = os.path.join("cases", ctx["case_slug"])
        case_entry = {
            "case_id": ctx["case_slug"], "raw_case_id": ctx.get("raw_case_id", ctx["case_slug"]), "exit_code": cmd_rc,
            "video": os.path.join(rel_case, "video.mp4"),
            "recording_meta": os.path.join(rel_case, "recording_meta.json"),
            "test_log": os.path.join(rel_case, "test.log"),
            "probe_log": os.path.join(rel_case, "probe.jsonl") if probe_active else None,
        }
        return RunManifestStore(ctx["run_abs"]).record_case(case_entry, platform=platform, udid=udid)


class IosProbeRunner:
    """iOS/iPadOS Simulator discovery, display profile lookup, doctor diagnostics, probe build, and capture."""

    def __init__(self, run_dir: str, udid: str = "booted") -> None:
        self.run_dir = os.path.abspath(run_dir)
        self.udid = udid

    @classmethod
    def build_probe(
        cls, out_path: str | None = None, sdk: str = "iphonesimulator", arch: str = "arm64",
        deployment_target: str = "18.0", source_path: str | None = None, force: bool = False,
    ) -> dict[str, Any]:
        """Compile the UIKit continuity probe dylib and return build metadata."""
        if sdk == "iphonesimulator":
            min_flag = f"-mios-simulator-version-min={deployment_target}"
        else:
            min_flag = f"-miphoneos-version-min={deployment_target}"
        return ProbeToolchain.compile_cached_probe(
            src=find_ios_probe_source(source_path), out_path=out_path, cache_subdir="ios-probe",
            dylib_name="AutoRefineContinuityProbe.dylib", sdk=sdk, arch=arch, deployment_target=deployment_target,
            min_flag=min_flag, frameworks=("Foundation", "UIKit", "QuartzCore", "CoreGraphics"), force=force,
        )

    @staticmethod
    def _query_simctl_json(resource: str, target_udid: str) -> dict[str, Any]:
        device_dir = os.path.expanduser(f"~/Library/Developer/CoreSimulator/Devices/{target_udid}")
        if target_udid.lower() != "booted" and "SIMULATOR_DEVICE_SET" not in os.environ and not os.path.isdir(device_dir):
            raise FileNotFoundError(target_udid)
        output = subprocess.check_output(
            ["xcrun", "simctl", "list", resource, "-j"], text=True, stderr=subprocess.DEVNULL, timeout=5,
        )
        return json.loads(output)

    @classmethod
    def resolve_display_profile(cls, udid: str, *, _bypass_run_mock: bool = False) -> dict[str, Any] | None:
        """Read screen dimensions and PPI. The private keyword is accepted for older callers."""
        target_udid = str(udid or "").strip()
        if not target_udid:
            return None

        try:
            devices_payload = cls._query_simctl_json("devices", target_udid)
            devices_by_runtime = devices_payload.get("devices") or {}
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

        want_booted = target_udid.lower() == "booted"
        expected_key = "state" if want_booted else "udid"
        expected_val = "booted" if want_booted else target_udid.lower()
        matched_device: dict[str, Any] | None = None
        for items in devices_by_runtime.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and str(item.get(expected_key) or "").strip().lower() == expected_val:
                    matched_device = item
                    break
            if matched_device is not None:
                break

        device_type_id = str((matched_device or {}).get("deviceTypeIdentifier") or "").strip()
        if not matched_device or not device_type_id:
            return None

        try:
            dt_payload = cls._query_simctl_json("devicetypes", target_udid)
            devicetypes = dt_payload.get("devicetypes") or []
        except (OSError, subprocess.SubprocessError, ValueError):
            return None

        matched_dt = next((dt for dt in devicetypes if isinstance(dt, dict) and dt.get("identifier") == device_type_id), None)
        bundle_path = str((matched_dt or {}).get("bundlePath") or "").strip()
        cap_path = os.path.join(bundle_path, "Contents", "Resources", "capabilities.plist") if bundle_path else ""
        if not matched_dt or not cap_path or not os.path.isfile(cap_path):
            return None

        try:
            with open(cap_path, "rb") as fh:
                sd = (plistlib.load(fh).get("capabilities") or {}).get("ScreenDimensionsCapability") or {}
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
            "device_type_id": device_type_id, "width_px": width_px, "height_px": height_px,
            "scale": scale, "ppi": ppi, "physical_width_mm": phys_w_mm, "physical_height_mm": phys_h_mm,
            "form_factor": form_factor, "source": "simctl_capabilities",
        }

    @classmethod
    def run_doctor(cls, platform: str = "ios", device: str = "", require_booted: bool = False) -> tuple[int, dict[str, Any]]:
        """Strictly read-only diagnostic check for iOS/iPadOS Simulator capture readiness."""
        plat_norm = (platform or "ios").strip().lower()
        if plat_norm not in ("ios", "ipados"):
            plat_norm = "ipados" if "ipad" in plat_norm else "ios"

        host_id = host_machine_id()
        diagnostics: list[str] = []
        capabilities: list[str] = []
        xcodebuild_path = clang_path = sdk_path = ffmpeg_path = ffprobe_path = None
        available_runtimes: list[dict[str, Any]] = []
        matching_devices: list[dict[str, Any]] = []

        def _result(code: int, status: str) -> tuple[int, dict[str, Any]]:
            return code, {
                "status": status, "exit_code": code, "host_id": host_id, "platform": plat_norm,
                "xcodebuild_path": xcodebuild_path, "clang_path": clang_path, "iphonesimulator_sdk_path": sdk_path,
                "ffmpeg_path": ffmpeg_path, "ffprobe_path": ffprobe_path,
                "available_runtimes": available_runtimes, "matching_devices": matching_devices,
                "capabilities": capabilities, "diagnostics": diagnostics,
            }

        def _lookup(cmd: list[str], fail_label: str) -> str | None:
            rc, out, err = _run_cmd(cmd, timeout=15.0)
            if rc != 0 or not out:
                diagnostics.append(f"{fail_label} ({rc}): {err or 'not found'}")
                return None
            return out.splitlines()[0].strip()

        def _simctl_json(xcrun_path: str, args: list[str], label: str) -> dict[str, Any] | None:
            rc, out, err = _run_cmd([xcrun_path, "simctl", *args, "--json"], timeout=15.0)
            if rc != 0 or not out:
                diagnostics.append(f"xcrun simctl {label} failed ({rc}): {err or 'empty output'}")
                return None
            try:
                return json.loads(out)
            except ValueError as exc:
                diagnostics.append(f"Invalid simctl {label.split()[-1]} JSON: {exc}")
                return None

        xcrun = shutil.which("xcrun")
        if not xcrun:
            diagnostics.append("xcrun was not found on PATH.")
            return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")

        xcodebuild_path = _lookup([xcrun, "--find", "xcodebuild"], "xcodebuild lookup failed")
        if not xcodebuild_path:
            return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")

        rt_payload = _simctl_json(xcrun, ["list", "runtimes"], "list runtimes")
        if rt_payload is None:
            return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")
        capabilities.append("xcode")

        clang_path = _lookup([xcrun, "--find", "clang"], "clang lookup failed")
        if clang_path:
            sdk_path = _lookup([xcrun, "--sdk", "iphonesimulator", "--show-sdk-path"], "iphonesimulator SDK lookup failed")
        if not clang_path or not sdk_path:
            return _result(EXIT_IOS_MISSING_CLANG, "missing_clang_for_probe")

        ffmpeg_path, ffprobe_path = shutil.which("ffmpeg"), shutil.which("ffprobe")
        if not ffmpeg_path or not ffprobe_path:
            missing_tools = [name for name, path in (("ffmpeg", ffmpeg_path), ("ffprobe", ffprobe_path)) if not path]
            diagnostics.append(f"Missing required media tool(s): {', '.join(missing_tools)}.")
            return _result(EXIT_IOS_MISSING_MEDIA_TOOLS, "missing_media_tools")

        available_rt_ids: set[str] = set()
        raw_runtimes = rt_payload.get("runtimes") if isinstance(rt_payload, dict) else None
        for rt in raw_runtimes or []:
            if not isinstance(rt, dict) or rt.get("isAvailable") is not True:
                continue
            rt_id, rt_name = str(rt.get("identifier") or ""), str(rt.get("name") or "")
            rt_text = f"{rt_id} {rt_name} {rt.get('platform') or ''}".lower()
            if "ios" in rt_text or "ipados" in rt_text:
                available_rt_ids.add(rt_id)
                available_runtimes.append({"identifier": rt_id, "name": rt_name, "version": str(rt.get("version") or "")})
        if not available_runtimes:
            diagnostics.append("No available iOS or iPadOS Simulator runtime was found.")
            return _result(EXIT_IOS_MISSING_RUNTIME_OR_DEVICE, "missing_simulator_runtime_or_device")

        dev_payload = _simctl_json(xcrun, ["list", "devices", "available"], "list devices")
        if dev_payload is None:
            return _result(EXIT_IOS_MISSING_XCODE, "missing_xcode_or_simctl")

        dev_filter = (device or "").strip().lower()
        raw_devices = dev_payload.get("devices") if isinstance(dev_payload, dict) else {}
        if isinstance(raw_devices, dict):
            for rt_key, devs in raw_devices.items():
                if (available_rt_ids and rt_key not in available_rt_ids) or not isinstance(devs, list):
                    continue
                for dev in devs:
                    if not isinstance(dev, dict) or dev.get("isAvailable") is False:
                        continue
                    d_udid, d_name, d_state = str(dev.get("udid") or ""), str(dev.get("name") or ""), str(dev.get("state") or "")
                    if dev_filter:
                        if d_udid.lower() != dev_filter and dev_filter not in d_name.lower():
                            continue
                    elif plat_norm == "ipados" and "ipad" not in d_name.lower():
                        continue
                    elif plat_norm == "ios" and "iphone" not in d_name.lower():
                        continue
                    if require_booted and d_state.lower() != "booted":
                        continue
                    matching_devices.append({"udid": d_udid, "name": d_name, "state": d_state, "runtime": rt_key})

        if not matching_devices:
            booted_prefix = "booted " if require_booted else ""
            device_suffix = f", device={device!r}" if device else ""
            diagnostics.append(
                f"No matching {booted_prefix}available Simulator device found for platform={plat_norm!r}{device_suffix}."
            )
            return _result(EXIT_IOS_MISSING_RUNTIME_OR_DEVICE, "missing_simulator_runtime_or_device")

        capabilities.append("simctl")
        return _result(EXIT_IOS_READY, "ready")

    @classmethod
    def resolve_probe_mode(cls, requested: str, command: list[str], probe_enabled: bool) -> str:
        """Resolve the Simulator probe injection mode (`off`, `xcuitest`, `direct`, or `auto`)."""
        if not probe_enabled:
            return "off"
        mode = requested.strip().lower()
        if mode in ("off", "xcuitest", "direct"):
            return mode
        if mode != "auto":
            raise ValueError(f"Unsupported probe mode: {requested}")
        basenames = [os.path.basename(tok) for tok in command[:4]]
        return "direct" if ("simctl" in basenames and "launch" in command[:5]) else "xcuitest"

    @classmethod
    def simctl_stderr_has_error(cls, stderr_lines: list[str]) -> str | None:
        """Return the first fatal recorder error line reported by `simctl recordVideo`, if any."""
        markers = ("error stopping video recorder", "invalid connection uuid", "error domain=")
        for raw in stderr_lines:
            low = raw.lower()
            if not low:
                continue
            if any(marker in low for marker in markers) or low.startswith(("error:", "an error was encountered")):
                return raw
        return None

    def _build_command_env(
        self, ctx: dict[str, Any], effective_probe_mode: str, resolved_dylib: str | None, extra_env: dict[str, str] | None
    ) -> dict[str, str]:
        cmd_env = {**os.environ, **(extra_env or {})}
        for key in list(cmd_env):
            if key.startswith(_IOS_CLEAN_ENV_PREFIXES) or key == "TEST_RUNNER_DYLD_INSERT_LIBRARIES":
                del cmd_env[key]
        cmd_env["AUTO_REFINE_CASE_ID"] = ctx["case_slug"]
        cmd_env["AUTO_REFINE_CASE_DIR"] = ctx["case_dir"]
        if effective_probe_mode != "off" and resolved_dylib:
            cmd_env["AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
            cmd_env["AUTO_REFINE_PROBE_LOG"] = ctx["probe_log_path"]
            prefix = "SIMCTL_CHILD_" if effective_probe_mode == "direct" else "TEST_RUNNER_"
            if effective_probe_mode == "direct":
                cmd_env["SIMCTL_CHILD_DYLD_INSERT_LIBRARIES"] = resolved_dylib
            else:
                cmd_env["TEST_RUNNER_AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
            cmd_env[f"{prefix}AUTO_REFINE_PROBE_LOG"] = ctx["probe_log_path"]
            for opt_key in ("AUTO_REFINE_PROBE_IDLE_GAP_MS", "AUTO_REFINE_PROBE_VERBOSE_TICKS"):
                if opt_key in cmd_env:
                    cmd_env[f"{prefix}{opt_key}"] = cmd_env[opt_key]
        return cmd_env

    def record_case(
        self, case_id: str, command: list[str], *, probe_dylib: str | None = None, auto_build_probe: bool = False,
        settle_after_sec: float = 0.25, probe_mode: str = "auto", startup_timeout_sec: float = 15.0,
        extra_env: dict[str, str] | None = None, app_bundle_id: str | None = None,
    ) -> dict[str, Any]:
        """Record an iOS or iPadOS Simulator test command with strict `CLOCK_UPTIME_RAW` startup handshake."""
        if not command:
            raise ValueError("A target command is required after `--`.")
        ctx = ProbeToolchain.preflight_case_workspace(
            self.run_dir, case_id, command, probe_dylib, auto_build_probe, build_ios_probe,
            app_bundle_id=app_bundle_id, probe_mode=probe_mode,
        )
        resolved_dylib = ctx["resolved_dylib"]
        effective_probe_mode = resolve_probe_mode(probe_mode, command, bool(resolved_dylib))

        rc_boot, out_boot, err_boot = _run_cmd(["xcrun", "simctl", "bootstatus", self.udid, "-b"])
        if rc_boot != 0:
            raise RuntimeError(f"Simulator {self.udid} failed bootstatus precheck (rc={rc_boot}): {err_boot or out_boot}")

        ProbeToolchain.reset_case_artifacts(ctx)

        t_request_media_time = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        rec_proc = subprocess.Popen(
            ["xcrun", "simctl", "io", self.udid, "recordVideo", "--codec=h264", "--force", ctx["video_path"]],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, bufsize=1,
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
            _stop_process(rec_proc)
            drain_thread.join(timeout=2.0)
            raise RuntimeError(
                f"simctl recordVideo startup handshake failed for case '{ctx['case_slug']}' "
                f"(handshake_ok={handshake_ok}, rc={rec_proc.poll()}, stderr={stderr_lines})"
            )

        record_start_media_time = record_start_holder[0]
        cmd_env = self._build_command_env(ctx, effective_probe_mode, resolved_dylib, extra_env)

        time.sleep(0.10)
        cmd_rc = ProbeToolchain.run_case_command(command, cmd_env, ctx["test_log_path"], settle_after_sec)

        early_rc = rec_proc.poll()
        if early_rc is not None:
            drain_thread.join(timeout=2.0)
            raise RuntimeError(f"simctl recordVideo exited unexpectedly before SIGINT (rc={early_rc}, stderr={stderr_lines})")

        rec_proc.send_signal(signal.SIGINT)
        try:
            rec_rc = rec_proc.wait(timeout=15.0)
        except subprocess.TimeoutExpired as exc:
            _stop_process(rec_proc)
            drain_thread.join(timeout=2.0)
            raise RuntimeError(
                f"simctl recordVideo timed out waiting for SIGINT finalization ({ctx['video_path']}); stderr={stderr_lines}"
            ) from exc

        drain_thread.join(timeout=2.0)
        if rec_proc.stderr is not None:
            with contextlib.suppress(OSError, ValueError):
                stderr_lines.extend(ln.strip() for ln in rec_proc.stderr.read().splitlines() if ln.strip())

        stderr_err = simctl_stderr_has_error(stderr_lines)
        if rec_rc != 0 or stderr_err is not None:
            raise RuntimeError(f"simctl recordVideo teardown failed (rc={rec_rc}, error={stderr_err!r}, stderr={stderr_lines})")

        t_stop_media_time = time.clock_gettime(time.CLOCK_UPTIME_RAW)
        meta_fields: dict[str, Any] = {
            "udid": self.udid, "t_request_media_time": t_request_media_time,
            "record_start_media_time": record_start_media_time, "t_stop_media_time": t_stop_media_time,
        }
        display_profile = resolve_simulator_display_profile(self.udid)
        if display_profile is not None:
            meta_fields["device_display"] = display_profile

        case_entry = ProbeToolchain.finalize_case_recording(
            ctx=ctx, platform="ios", udid=self.udid, cmd_rc=cmd_rc,
            probe_active=effective_probe_mode != "off" and bool(resolved_dylib), probe_mode=effective_probe_mode,
            probe_err_hint="Check the Simulator launch target and probe environment.",
            rec_meta_fields=meta_fields, empty_video_detail=f"simctl stderr: {stderr_lines}",
        )
        return {
            "run_dir": ctx["run_abs"], "case": case_entry, "t_request_media_time": t_request_media_time,
            "record_start_media_time": record_start_media_time, "probe_mode": effective_probe_mode,
            "simctl_stderr": stderr_lines,
        }


class MacosRecorderManager:
    """macOS recorder app resolution, local env config, release install/uninstall, signing/notarization, and doctor."""

    @classmethod
    def resolve_expected_app_path(cls, recorder_app: str | None = None) -> str:
        """Resolve the configured `AutoRefineMacRecorder.app` path without requiring it on disk."""
        raw = (recorder_app or "").strip() or os.environ.get(RECORDER_APP_ENV, "").strip() or DEFAULT_RECORDER_APP_PATH
        return os.path.abspath(os.path.expanduser(raw))

    @classmethod
    def resolve_expected_bundle_id(cls, bundle_id: str | None = None) -> str:
        """Resolve expected CFBundleIdentifier for `AutoRefineMacRecorder.app`."""
        return (bundle_id or "").strip() or os.environ.get(RECORDER_BUNDLE_ID_ENV, "").strip() or DEFAULT_RECORDER_BUNDLE_ID

    @classmethod
    def resolve_app_path(cls, recorder_app: str | None = None) -> str:
        """Resolve and validate the installed signed `AutoRefineMacRecorder.app` path."""
        app_path = resolve_expected_recorder_app_path(recorder_app)
        exec_path = os.path.join(app_path, "Contents", "MacOS", "AutoRefineMacRecorder")
        if not os.path.isdir(app_path) or not os.path.isfile(exec_path):
            raise RuntimeError(
                f"Signed macOS recorder app bundle not found at '{app_path}'. "
                "Install via `autorefine.py capture macos install-recorder` or build with "
                "`autorefine.py capture build-macos-probe --target recorder` using an Apple Developer signing identity."
            )
        return app_path

    @classmethod
    def read_bundle_id(cls, app_path: str) -> str | None:
        return str(ProbeToolchain.read_app_plist(app_path).get("CFBundleIdentifier") or "").strip() or None

    @classmethod
    def resolve_bundle_id(cls, bundle_id: str | None = None) -> str:
        raw = resolve_expected_recorder_bundle_id(bundle_id)
        if not raw or any(ch.isspace() for ch in raw):
            raise ValueError(f"Invalid macOS recorder bundle identifier: {raw!r}")
        return raw

    @classmethod
    def resolve_sign_identity(cls, sign_identity: str | None = None) -> str:
        raw = (sign_identity if sign_identity is not None else os.environ.get(SIGN_IDENTITY_ENV, "")).strip()
        if not raw or raw == "-":
            raise ValueError(
                f"A valid Apple Developer signing identity is required via --sign-identity or {SIGN_IDENTITY_ENV}; "
                "ad-hoc signing ('-') and empty identities are prohibited for both debug and release builds."
            )
        return raw

    @classmethod
    def resolve_notary_profile(cls, notary_profile: str | None = None) -> str | None:
        raw = (notary_profile if notary_profile is not None else os.environ.get(NOTARY_PROFILE_ENV, "")).strip()
        return raw or None

    @classmethod
    def resolve_notary_keychain(cls, notary_keychain: str | None = None) -> str | None:
        raw = (notary_keychain if notary_keychain is not None else os.environ.get(NOTARY_KEYCHAIN_ENV, "")).strip()
        return os.path.abspath(os.path.expanduser(raw)) if raw else None

    @classmethod
    def resolve_local_env_config_path(cls, config_path: str | None = None) -> str:
        """Resolve per-machine environment config path outside shared repository configs."""
        raw = (config_path or "").strip() or os.environ.get(LOCAL_ENV_CONFIG_ENV, "").strip() or LOCAL_ENV_CONFIG_PATH
        return os.path.abspath(os.path.expanduser(raw))

    @classmethod
    def load_local_env_config(cls, config_path: str | None = None) -> dict[str, Any]:
        """Load machine-local macOS execution topology preferences."""
        path = resolve_local_env_config_path(config_path)
        return load_json(path) if os.path.isfile(path) else {}

    @classmethod
    def save_local_env_config(
        cls, mode: str | None = None, vm_provider: str | None = None, vm_target: str | None = None,
        environment_fingerprint: str | None = None, config_path: str | None = None, os_version: str | None = None,
        decline_vm: bool = False, clear_vm_decline: bool = False, last_doctor_status: str | None = None,
    ) -> dict[str, Any]:
        """Persist machine-local macOS execution topology preferences outside the project repo."""
        if decline_vm and clear_vm_decline:
            raise ValueError("Cannot specify both decline_vm and clear_vm_decline.")

        path = resolve_local_env_config_path(config_path)
        existing = load_local_env_config(path)

        if mode is not None:
            if mode not in _VALID_MACOS_EXECUTION_MODES:
                raise ValueError(f"Unsupported macOS execution mode: {mode!r}")
            resolved_mode, resolved_provider, resolved_target = mode, vm_provider, vm_target
            resolved_os_version = (os_version.strip() or None) if isinstance(os_version, str) else os_version
        else:
            has_update = any((
                decline_vm, clear_vm_decline, os_version is not None, vm_provider is not None,
                vm_target is not None, environment_fingerprint is not None, last_doctor_status is not None,
            ))
            if not has_update:
                raise ValueError(f"Unsupported macOS execution mode: {mode!r}")
            existing_mode = existing.get("macos_execution_mode")
            resolved_mode = existing_mode if existing_mode in _VALID_MACOS_EXECUTION_MODES else "local"
            resolved_provider = vm_provider if vm_provider is not None else existing.get("vm_provider")
            resolved_target = vm_target if vm_target is not None else existing.get("vm_target")
            if os_version is not None:
                resolved_os_version = (os_version.strip() or None) if isinstance(os_version, str) else os_version
            else:
                resolved_os_version = existing.get("os_version")

        now_utc = utc_now_iso()
        target_key = f"{resolved_mode}:{resolved_provider or ''}:{resolved_target or ''}:{resolved_os_version or ''}"
        can_reuse_fp = mode is None and os_version is None and vm_provider is None and vm_target is None
        fallback_fp = existing.get("environment_fingerprint") if can_reuse_fp else None
        resolved_fp = environment_fingerprint or fallback_fp or target_key

        targets = dict(existing["targets"]) if isinstance(existing.get("targets"), dict) else {}
        prev_target = targets.get(target_key) if isinstance(targets.get(target_key), dict) else {}
        doctor_status = last_doctor_status if last_doctor_status is not None else prev_target.get("last_doctor_status")

        target_entry = {
            "macos_execution_mode": resolved_mode, "vm_provider": resolved_provider, "vm_target": resolved_target,
            "os_version": resolved_os_version, "environment_fingerprint": resolved_fp,
            "last_doctor_status": doctor_status, "updated_at_utc": now_utc,
        }
        targets[target_key] = target_entry
        payload = {k: v for k, v in existing.items() if k not in ("provider_scope", "migration_recheck_required")}
        payload.update(target_entry)
        payload["targets"] = targets
        if decline_vm:
            payload["declined_vm_recommendation"] = True
            payload["declined_vm_at_utc"] = now_utc
        elif clear_vm_decline:
            payload["declined_vm_recommendation"] = False
            payload.pop("declined_vm_at_utc", None)

        save_json(path, payload)
        return {"config_path": path, **payload}

    @classmethod
    def parse_sha256sums_entry(cls, text: str, filename: str) -> str:
        for raw_line in text.splitlines():
            parts = raw_line.strip().split()
            if len(parts) >= 2 and os.path.basename(parts[-1].lstrip("*")) == filename:
                return parts[0].lower()
        raise RuntimeError(f"Checksum entry for '{filename}' not found in SHA256SUMS")

    @classmethod
    def verify_signature(
        cls, app_path: str, bundle_id: str | None = None, require_release: bool = False
    ) -> dict[str, Any]:
        """Validate quarantine status, code signature, no-cdhash requirement, and optional notarization/Gatekeeper."""
        resolved_app = os.path.abspath(os.path.expanduser(app_path))
        expected_bundle_id = resolve_expected_recorder_bundle_id(bundle_id)
        actual_bundle_id = read_bundle_id_from_app(resolved_app)
        eff_bundle = actual_bundle_id or expected_bundle_id

        def _fail(reason: str, *, has_quarantine: bool = False, dr: str | None = None) -> dict[str, Any]:
            return {
                "valid": False, "bundle_id": eff_bundle, "expected_bundle_id": expected_bundle_id,
                "has_quarantine": has_quarantine, "require_release": require_release,
                "designated_requirement": dr, "reason": reason,
            }

        if actual_bundle_id and actual_bundle_id != expected_bundle_id:
            return _fail(f"Unexpected CFBundleIdentifier '{actual_bundle_id}' (expected '{expected_bundle_id}')")

        rc_x, out_x, _ = _run_cmd(["xattr", "-p", "com.apple.quarantine", resolved_app])
        if rc_x == 0:
            return _fail(f"App carries com.apple.quarantine attribute ({out_x!r})", has_quarantine=True)

        rc_v, out_v, err_v = _run_cmd(["codesign", "--verify", "--deep", "--strict", resolved_app])
        if rc_v != 0:
            return _fail(f"codesign --verify failed: {err_v or out_v}")

        rc_dr, out_dr, err_dr = _run_cmd(["codesign", "-dr", "-", resolved_app])
        dr_out = "\n".join(part for part in (out_dr, err_dr) if part).strip()
        if rc_dr != 0:
            return _fail(f"codesign -dr - failed: {dr_out}", dr=dr_out or None)

        dr_err = ProbeToolchain.designated_requirement_error(dr_out, expected_bundle_id)
        if dr_err:
            return _fail(dr_err, dr=dr_out)

        if require_release:
            release_checks = (
                ("stapler validate", ["xcrun", "stapler", "validate", resolved_app]),
                ("spctl Gatekeeper check", ["spctl", "-a", "-vv", resolved_app]),
            )
            for tool_name, cmd in release_checks:
                rc_r, out_r, err_r = _run_cmd(cmd)
                if rc_r != 0:
                    return _fail(f"{tool_name} failed: {err_r or out_r}", dr=dr_out)

        return {
            "valid": True, "bundle_id": eff_bundle, "expected_bundle_id": expected_bundle_id,
            "has_quarantine": False, "require_release": require_release,
            "designated_requirement": dr_out, "reason": None,
        }

    @classmethod
    def verify_signed_app(cls, app_path: str, bundle_id: str) -> str:
        subprocess.check_call(["codesign", "--verify", "--deep", "--strict", app_path])
        req_out = subprocess.check_output(["codesign", "-dr", "-", app_path], stderr=subprocess.STDOUT, text=True)
        err = ProbeToolchain.designated_requirement_error(req_out, bundle_id)
        if err:
            raise RuntimeError(f"Code signing {err}: {req_out.strip()!r}")
        return req_out.strip()

    @classmethod
    def check_update(
        cls, app_path: str | None = None, release_api_url: str | None = None,
        timeout_sec: float = 3.0, opener: Any = None,
    ) -> dict[str, Any]:
        """Non-blocking check comparing installed recorder version against latest GitHub Release."""
        resolved_app = resolve_expected_recorder_app_path(app_path)
        exec_path = os.path.join(resolved_app, "Contents", "MacOS", "AutoRefineMacRecorder")
        installed = os.path.isdir(resolved_app) and os.path.isfile(exec_path)
        plist_data = ProbeToolchain.read_app_plist(resolved_app)
        short_ver = str(plist_data.get("CFBundleShortVersionString") or "").strip() or None
        bundle_ver = str(plist_data.get("CFBundleVersion") or "").strip() or None
        installed_version = short_ver or bundle_ver
        api_url = (release_api_url or "").strip() or os.environ.get(RELEASE_API_URL_ENV, "").strip() or DEFAULT_RELEASE_API_URL
        bounded = max(0.1, float(timeout_sec))

        try:
            if opener is not None:
                resp = opener(api_url, timeout=bounded)
            else:
                req = urllib.request.Request(
                    api_url, headers={"Accept": "application/vnd.github+json", "User-Agent": "auto-refine"}
                )
                resp = urllib.request.urlopen(req, timeout=bounded)
            with resp:
                payload = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not isinstance(payload, dict):
                raise ValueError("Unexpected release API payload type")

            tag_name = str(payload.get("tag_name") or payload.get("version") or payload.get("name") or "").strip() or None
            latest_parsed = ProbeToolchain.parse_semver(tag_name)
            if latest_parsed is None:
                raise ValueError(f"Unable to parse release version from tag {tag_name!r}")

            base_ver = ".".join(str(x) for x in latest_parsed[0])
            latest_version = f"{base_ver}-{latest_parsed[2]}" if latest_parsed[2] else base_ver
            inst_parsed = ProbeToolchain.parse_semver(short_ver) or ProbeToolchain.parse_semver(bundle_ver)
            return {
                "checked": True, "update_available": bool(inst_parsed is not None and latest_parsed > inst_parsed),
                "installed": installed, "installed_version": installed_version, "bundle_version": bundle_ver,
                "latest_version": latest_version, "tag_name": tag_name, "release_url": payload.get("html_url"),
                "error": None,
            }
        except Exception as exc:
            return {
                "checked": False, "update_available": False, "installed": installed,
                "installed_version": installed_version, "bundle_version": bundle_ver,
                "latest_version": None, "tag_name": None, "release_url": None, "error": f"{type(exc).__name__}: {exc}",
            }

    @classmethod
    def install_bundle_atomically(cls, staged_app: str, dest_app: str) -> None:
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
            shutil.rmtree(staging_copy, ignore_errors=True)
            raise
        if os.path.lexists(backup_copy):
            shutil.rmtree(backup_copy, ignore_errors=True)

    @classmethod
    def build_app(
        cls, app_path: str | None = None, sign_identity: str | None = None, bundle_id: str | None = None,
        notary_profile: str | None = None, notary_keychain: str | None = None, sdk: str = "macosx",
        arch: str = "arm64", deployment_target: str = "15.0", source_path: str | None = None,
        bundle_version: str = "1", force: bool = False,
    ) -> dict[str, Any]:
        """Compile, sign, optionally notarize, and install `AutoRefineMacRecorder.app`."""
        identity = resolve_sign_identity(sign_identity)
        resolved_app = resolve_expected_recorder_app_path(app_path)
        resolved_bundle_id = resolve_recorder_bundle_id(bundle_id)
        resolved_notary = resolve_notary_profile(notary_profile)
        resolved_keychain = resolve_notary_keychain(notary_keychain)
        src = find_recorder_source(source_path)
        src_hash = sha256_file(src)

        plist_bytes = plistlib.dumps(
            {
                "CFBundleIdentifier": resolved_bundle_id, "CFBundleName": "AutoRefineMacRecorder",
                "CFBundleDisplayName": "AutoRefineMacRecorder", "CFBundleExecutable": "AutoRefineMacRecorder",
                "CFBundlePackageType": "APPL", "CFBundleVersion": str(bundle_version),
                "CFBundleShortVersionString": "1.0.0", "LSMinimumSystemVersion": deployment_target,
                "LSUIElement": True,
                "NSScreenCaptureUsageDescription": (
                    "AutoRefineMacRecorder captures screen video during automated visual UI verification runs."
                ),
            },
            fmt=plistlib.FMT_XML, sort_keys=True,
        )
        cache_key = json.dumps(
            {
                "sdk": sdk, "arch": arch, "deployment_target": deployment_target, "bundle_id": resolved_bundle_id,
                "bundle_version": str(bundle_version), "sign_identity": identity,
                "notary_profile": resolved_notary or "", "src_hash": src_hash, "plist_hash": sha256_bytes(plist_bytes),
            },
            sort_keys=True,
        )
        dest_exec = os.path.join(resolved_app, "Contents", "MacOS", "AutoRefineMacRecorder")
        stamp_name = f"stamp-{sha256_text(os.path.abspath(resolved_app))[:16]}.json"
        stamp_path = os.path.join(os.path.expanduser("~"), ".cache", "auto-refine", "macos-recorder", stamp_name)

        def _result(designated_req: str, cached: bool) -> dict[str, Any]:
            return {
                "app_path": resolved_app, "executable_path": dest_exec, "bundle_id": resolved_bundle_id,
                "sign_identity": identity, "designated_requirement": designated_req, "notarized": bool(resolved_notary),
                "source_path": src, "sdk": sdk, "arch": arch, "deployment_target": deployment_target,
                "sha256": src_hash, "cached": cached,
            }

        if not force and os.path.isdir(resolved_app) and os.path.isfile(dest_exec) and os.path.isfile(stamp_path):
            with contextlib.suppress(OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
                if load_json(stamp_path).get("cache_key") == cache_key:
                    return _result(verify_signed_app(resolved_app, resolved_bundle_id), True)

        sdk_path = subprocess.check_output(["xcrun", "--sdk", sdk, "--show-sdk-path"], text=True).strip()
        frameworks = (
            "Foundation", "AppKit", "ScreenCaptureKit", "AVFoundation",
            "CoreMedia", "CoreVideo", "CoreGraphics", "QuartzCore",
        )
        fw_flags = [arg for fw in frameworks for arg in ("-framework", fw)]

        with tempfile.TemporaryDirectory() as stage_dir:
            staged_app = os.path.join(stage_dir, os.path.basename(resolved_app))
            staged_contents = os.path.join(staged_app, "Contents")
            os.makedirs(os.path.join(staged_contents, "MacOS"), exist_ok=True)
            with open(os.path.join(staged_contents, "Info.plist"), "wb") as pfh:
                pfh.write(plist_bytes)

            subprocess.check_call([
                "xcrun", "clang", "-fobjc-arc", "-Wno-deprecated-declarations", "-Os", "-arch", arch,
                "-isysroot", sdk_path, f"-mmacosx-version-min={deployment_target}", *fw_flags,
                src, "-o", os.path.join(staged_contents, "MacOS", "AutoRefineMacRecorder"),
            ])
            subprocess.check_call([
                "codesign", "--force", "--sign", identity, "--options", "runtime",
                "--timestamp", "--identifier", resolved_bundle_id, staged_app,
            ])
            designated_req = verify_signed_app(staged_app, resolved_bundle_id)

            if resolved_notary:
                with tempfile.TemporaryDirectory() as tmp_notary:
                    zip_path = os.path.join(tmp_notary, "AutoRefineMacRecorder.zip")
                    subprocess.check_call(["ditto", "-c", "-k", "--keepParent", staged_app, zip_path])
                    sub_cmd = ["xcrun", "notarytool", "submit", zip_path, "--keychain-profile", resolved_notary]
                    if resolved_keychain:
                        sub_cmd.extend(["--keychain", resolved_keychain])
                    subprocess.check_call([*sub_cmd, "--wait"])
                    subprocess.check_call(["xcrun", "stapler", "staple", staged_app])
                    subprocess.check_call(["xcrun", "stapler", "validate", staged_app])
                designated_req = verify_signed_app(staged_app, resolved_bundle_id)

            install_bundle_atomically(staged_app, resolved_app)

        save_json(stamp_path, {"cache_key": cache_key, "app_path": resolved_app})
        return _result(designated_req, False)

    @classmethod
    def package_release(cls, app_path: str, out_dir: str, arch: str = "arm64") -> dict[str, Any]:
        """Package a verified signed `.app` bundle into a release zip and `SHA256SUMS`."""
        resolved_app = os.path.abspath(os.path.expanduser(app_path))
        plist_path = os.path.join(resolved_app, "Contents", "Info.plist")
        if not os.path.isfile(plist_path):
            raise FileNotFoundError(f"Recorder Info.plist not found at {plist_path}")
        bundle_id = read_bundle_id_from_app(resolved_app) or ""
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
        digest = sha256_file(archive_path)
        sums_path = os.path.join(resolved_out, "SHA256SUMS")
        with open(sums_path, "w", encoding="utf-8") as sfh:
            sfh.write(f"{digest}  {archive_name}\n")
        return {"release_archive": archive_path, "release_sha256": digest, "sha256sums_path": sums_path}

    @classmethod
    def _download_release_archive(
        cls, work_dir: str, release_url: str | None, sha256: str | None, sha256_url: str | None
    ) -> tuple[str, str]:
        dl_url = (release_url or "").strip() or os.environ.get(RELEASE_URL_ENV, "").strip() or DEFAULT_RELEASE_ARCHIVE_URL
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

        actual_hash = sha256_file(archive_path).lower()
        if actual_hash != expected_hash:
            raise RuntimeError(f"Downloaded archive SHA-256 mismatch: got {actual_hash}, expected {expected_hash}")
        return archive_path, actual_hash

    @classmethod
    def install_app(
        cls, app_path: str | None = None, from_archive: str | None = None, from_app: str | None = None,
        release_url: str | None = None, sha256: str | None = None, sha256_url: str | None = None,
        allow_dev_signed: bool = False, remove_legacy_applications: bool = False,
    ) -> dict[str, Any]:
        """Download/import, clear quarantine unconditionally, verify signature, and atomically install `.app`."""
        dest_app = resolve_expected_recorder_app_path(app_path)
        if sum(bool(x) for x in (from_archive, from_app, release_url)) > 1:
            raise ValueError("Specify at most one of from_archive, from_app, or release_url.")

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
                    actual_hash = sha256_file(archive_path).lower()
                    if sha256 and actual_hash != sha256.strip().lower():
                        raise RuntimeError(
                            f"SHA-256 mismatch for '{archive_path}': got {actual_hash}, expected {sha256.strip().lower()}"
                        )
                else:
                    source_kind = "release_download"
                    archive_path, actual_hash = cls._download_release_archive(work_dir, release_url, sha256, sha256_url)
                verified_sha256 = actual_hash

                extract_dir = os.path.join(work_dir, "extracted")
                os.makedirs(extract_dir, exist_ok=True)
                rc_d, out_d, err_d = _run_cmd(["ditto", "-x", "-k", archive_path, extract_dir])
                if rc_d != 0:
                    raise RuntimeError(f"Failed to extract recorder archive: {err_d or out_d}")
                staged_app = _locate_extracted_app(extract_dir)

            _run_cmd(["xattr", "-dr", "com.apple.quarantine", staged_app])
            sig_info = verify_recorder_app_signature(staged_app, require_release=not allow_dev_signed)
            if not sig_info.get("valid"):
                raise RuntimeError(f"Downloaded/staged recorder failed signature validation: {sig_info.get('reason')}")
            install_bundle_atomically(staged_app, dest_app)

        legacy_abs = os.path.abspath(LEGACY_APPLICATIONS_APP_PATH)
        legacy_removed = False
        if remove_legacy_applications and dest_app != legacy_abs and os.path.lexists(legacy_abs):
            shutil.rmtree(legacy_abs)
            legacy_removed = True

        return {
            "installed": True, "source_kind": source_kind, "app_path": dest_app, "sha256": verified_sha256,
            "quarantine_cleared": True, "legacy_removed": legacy_removed, "signature": sig_info,
        }

    @classmethod
    def uninstall_app(
        cls, app_path: str | None = None, config_path: str | None = None, cache_dir: str | None = None,
        purge_config: bool = False, dry_run: bool = False,
    ) -> dict[str, Any]:
        """Stop running recorder processes and remove `.app` bundle, probe cache, and optional config."""
        resolved_app = resolve_expected_recorder_app_path(app_path)
        resolved_config = resolve_local_env_config_path(config_path)
        resolved_cache = os.path.abspath(os.path.expanduser(cache_dir or os.path.join("~", ".cache", "auto-refine")))
        stopped_processes = False if dry_run else (_run_cmd(["pkill", "-x", "AutoRefineMacRecorder"])[0] == 0)

        removed_paths: list[str] = []
        kept_paths: list[str] = []

        def _remove_entry(target: str) -> bool:
            if not os.path.lexists(target):
                return False
            if not dry_run:
                if os.path.isdir(target) and not os.path.islink(target):
                    shutil.rmtree(target)
                else:
                    os.unlink(target)
            removed_paths.append(target)
            return True

        app_removed = _remove_entry(resolved_app)
        _remove_entry(resolved_cache)
        config_removed = False
        if purge_config and os.path.lexists(resolved_config):
            config_removed = _remove_entry(resolved_config)
        elif not purge_config and os.path.lexists(resolved_config):
            kept_paths.append(resolved_config)

        parent_dir = os.path.dirname(resolved_app)
        if app_removed and os.path.basename(parent_dir) == "AutoRefine" and os.path.isdir(parent_dir):
            if not dry_run:
                if not os.listdir(parent_dir):
                    os.rmdir(parent_dir)
                    removed_paths.append(parent_dir)
            else:
                gone = {os.path.basename(resolved_app)}
                if config_removed and os.path.dirname(resolved_config) == parent_dir:
                    gone.add(os.path.basename(resolved_config))
                if not [entry for entry in os.listdir(parent_dir) if entry not in gone]:
                    removed_paths.append(parent_dir)

        return {
            "dry_run": bool(dry_run), "stopped_processes": stopped_processes, "app_path": resolved_app,
            "cache_dir": resolved_cache, "config_path": resolved_config,
            "removed_paths": removed_paths, "kept_paths": kept_paths,
        }

    @classmethod
    def check_unlocked_desktop_session(cls) -> dict[str, Any]:
        """Verify the target macOS host has an active unlocked Aqua GUI session for the current user."""
        current_user = getpass.getuser()
        rc_s, console_user, _ = _run_cmd(["stat", "-f", "%Su", "/dev/console"])

        def _locked(reason: str, cuser: str | None) -> dict[str, Any]:
            return {
                "unlocked": False, "current_user": current_user, "console_user": cuser,
                "screen_locked": True, "reason": reason,
            }

        if rc_s != 0 or not console_user or console_user in ("root", "loginwindow"):
            return _locked(
                f"No active GUI desktop user on /dev/console (got {console_user!r}, expected {current_user!r})",
                console_user or None,
            )
        if console_user != current_user:
            return _locked(
                f"Desktop /dev/console belongs to '{console_user}', not current user '{current_user}'",
                console_user,
            )
        _, ioreg_out, _ = _run_cmd(["ioreg", "-n", "Root", "-d1"])
        if "CGSSessionScreenIsLocked = Yes" in ioreg_out or "IOConsoleLocked = Yes" in ioreg_out:
            return _locked("Desktop GUI session is currently locked", console_user)

        return {
            "unlocked": True, "current_user": current_user, "console_user": console_user,
            "screen_locked": False, "reason": None,
        }

    @classmethod
    def has_screen_capture_permission(cls, recorder_app: str | None = None) -> bool:
        """Query Screen Recording permission from the `.app` bundle via LaunchServices."""
        try:
            app_path = resolve_recorder_app_path(recorder_app)
        except RuntimeError:
            return False

        with tempfile.TemporaryDirectory() as tmp_dir:
            perm_file = os.path.join(tmp_dir, "perm.txt")
            _run_cmd(["open", "-n", "-g", "-W", app_path, "--args", "--check-permission", perm_file], timeout=10.0)
            with contextlib.suppress(OSError):
                with open(perm_file, "r", encoding="utf-8") as fh:
                    return fh.read().strip() == "1"
            return False

    @classmethod
    def run_smoke_frame_check(cls, app_path: str, timeout_sec: float = 2.5) -> dict[str, Any]:
        """Verify non-blocking 1-frame ScreenCaptureKit capture (catches 30-day consent modals)."""
        bounded = max(0.2, float(timeout_sec))
        with tempfile.TemporaryDirectory() as tmp_dir:
            out_json = os.path.join(tmp_dir, "smoke.json")
            rc, _, err = _run_cmd(
                ["open", "-n", "-g", "-W", app_path, "--args", "--smoke-frame", out_json, "--timeout-sec", f"{bounded:.2f}"],
                timeout=bounded + 1.5,
            )
            if rc == 127 and not os.path.isfile(out_json):
                return {"ok": False, "reason": "timeout_or_consent_required", "message": f"Smoke frame check failed: {err}"}
            if not os.path.isfile(out_json):
                return {"ok": False, "reason": "no_output", "message": "Smoke frame probe exited without writing status JSON."}
            try:
                return load_json(out_json)
            except (OSError, ValueError) as exc:
                return {"ok": False, "reason": "invalid_output", "message": str(exc)}

    @classmethod
    def detect_virtual_machine(cls) -> dict[str, Any]:
        """Detect whether the current macOS runtime is inside a virtual machine."""
        rc, out, _ = _run_cmd(["sysctl", "-n", "kern.hv_vmm_present"], timeout=3.0)
        return {"is_vm": rc == 0 and out == "1"}

    @classmethod
    def run_doctor(
        cls, recorder_app: str | None = None, require_release_signature: bool = False, smoke_timeout_sec: float = 2.5,
        check_update: bool = False, check_probe_compat: bool = False, target_app: str | None = None,
    ) -> dict[str, Any]:
        """Strictly read-only diagnostic check for macOS Screen Recording readiness."""
        t_start = time.monotonic()
        resolved_app = resolve_expected_recorder_app_path(recorder_app)
        legacy_abs = os.path.abspath(LEGACY_APPLICATIONS_APP_PATH)
        legacy_duplicate = resolved_app != legacy_abs and os.path.exists(legacy_abs)
        vm_info = detect_virtual_machine_environment()
        vm_notice = VM_IMAGE_CAPTURE_BEHAVIOR_NOTICE if vm_info.get("is_vm") else None

        checks: dict[str, Any] = {
            "recorder_app": resolved_app, "legacy_duplicate_path": legacy_abs if legacy_duplicate else None,
            "legacy_duplicate_present": legacy_duplicate, "virtual_machine": vm_info,
            "installed": False, "signature": None,
            "multimedia_tools": {"ffmpeg": shutil.which("ffmpeg"), "ffprobe": shutil.which("ffprobe")},
            "desktop_session": None, "preflight_permission": None, "smoke_frame": None,
        }
        if check_probe_compat:
            checks["probe_compat"] = check_probe_compatibility(target_app=target_app)

        def _finish(status: str, exit_code: int, remediation: str) -> dict[str, Any]:
            if check_update and "update" not in checks:
                checks["update"] = check_recorder_update(app_path=resolved_app, timeout_sec=3.0)
            final_rem = remediation
            if vm_notice and exit_code == EXIT_PERMISSION_OR_CONSENT:
                final_rem = f"{remediation} VM image note: {vm_notice}" if remediation else vm_notice
            return {
                "status": status, "exit_code": exit_code, "host_id": host_machine_id(),
                "elapsed_sec": round(time.monotonic() - t_start, 3), "recorder_app": resolved_app,
                "checks": checks, "vm_image_notice": vm_notice, "remediation": final_rem,
            }

        if legacy_duplicate:
            return _finish(
                "duplicate_legacy_app", EXIT_DUPLICATE_LEGACY_APP,
                f"Remove legacy bundle '{legacy_abs}' (or pass --remove-legacy-applications to install-recorder) "
                "to avoid duplicate Screen Recording toggles in System Settings.",
            )

        exec_path = os.path.join(resolved_app, "Contents", "MacOS", "AutoRefineMacRecorder")
        installed = os.path.isdir(resolved_app) and os.path.isfile(exec_path)
        checks["installed"] = installed
        if not installed:
            return _finish(
                "recorder_missing", EXIT_RECORDER_MISSING,
                f"Run `autorefine.py capture macos install-recorder` to install AutoRefineMacRecorder.app at '{resolved_app}'.",
            )

        sig_info = verify_recorder_app_signature(resolved_app, require_release=require_release_signature)
        checks["signature"] = sig_info
        if not sig_info.get("valid"):
            return _finish(
                "signature_or_quarantine_invalid", EXIT_SIGNATURE_OR_QUARANTINE,
                f"Reinstall a verified signed bundle to '{resolved_app}' (reason: {sig_info.get('reason')}).",
            )

        if not checks["multimedia_tools"]["ffmpeg"] or not checks["multimedia_tools"]["ffprobe"]:
            return _finish(
                "multimedia_tools_missing", EXIT_MULTIMEDIA_TOOLS_MISSING,
                "Install `ffmpeg` and `ffprobe` on the target macOS host so recorded videos can be sliced.",
            )

        session_info = check_unlocked_desktop_session()
        checks["desktop_session"] = session_info
        if not session_info.get("unlocked"):
            return _finish(
                "desktop_session_locked_or_missing", EXIT_DESKTOP_SESSION_LOCKED,
                f"Ensure target user desktop session is logged in and unlocked ({session_info.get('reason')}).",
            )

        preflight_ok = has_screen_capture_permission(resolved_app)
        checks["preflight_permission"] = preflight_ok
        if not preflight_ok:
            return _finish(
                "permission_or_consent_required", EXIT_PERMISSION_OR_CONSENT,
                "Run `autorefine.py capture macos request-permission` (or toggle AutoRefineMacRecorder in "
                "System Settings > Privacy & Security > Screen & System Audio Recording).",
            )

        smoke_info = run_smoke_frame_check(resolved_app, timeout_sec=smoke_timeout_sec)
        checks["smoke_frame"] = smoke_info
        if not smoke_info.get("ok"):
            if smoke_info.get("reason") == "system_consent_modal_present":
                modal = smoke_info.get("modal") or {}
                owner = modal.get("owner") or "UserNotificationCenter"
                layer = modal.get("layer")
                modal_label = f"{owner} (layer {layer})" if layer is not None else str(owner)
                rem_msg = (
                    f"Blocking macOS system dialog detected on screen ({modal_label}). "
                    'Click Allow on the on-screen "AutoRefineMacRecorder is requesting to bypass the system private '
                    'window picker and directly access your screen and audio" dialog in the target desktop GUI window, '
                    "then re-run doctor."
                )
            else:
                rem_msg = (
                    f"Live 1-frame capture blocked ({smoke_info.get('message')}). "
                    "Re-confirm Screen Recording in System Settings or reset TCC via "
                    f"`tccutil reset ScreenCapture {sig_info.get('bundle_id')}`."
                )
            return _finish("permission_or_consent_required", EXIT_PERMISSION_OR_CONSENT, rem_msg)

        if check_probe_compat and not (checks.get("probe_compat") or {}).get("compatible"):
            guidance = str((checks.get("probe_compat") or {}).get("guidance") or "macOS probe compatibility check failed.")
            return _finish("probe_compat_failed", EXIT_PROBE_COMPAT, guidance)

        return _finish("ready", EXIT_READY, "")

    @classmethod
    def request_screen_capture_permission(
        cls, recorder_app: str | None = None, open_settings: bool = True
    ) -> dict[str, Any]:
        """Register `AutoRefineMacRecorder.app` into Screen Recording settings and guide grant/recovery."""
        app_path = resolve_recorder_app_path(recorder_app)
        bundle_id = read_bundle_id_from_app(app_path) or DEFAULT_RECORDER_BUNDLE_ID
        granted = False

        with tempfile.TemporaryDirectory() as tmp_dir:
            perm_file = os.path.join(tmp_dir, "perm.txt")
            _run_cmd(["open", "-n", "-g", "-W", app_path, "--args", "--request-permission", perm_file], timeout=15.0)
            if os.path.isfile(perm_file):
                with open(perm_file, "r", encoding="utf-8") as fh:
                    granted = fh.read().strip() == "1"

        settings_opened = False
        if not granted and open_settings:
            rc_open, _, _ = _run_cmd(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"])
            settings_opened = rc_open == 0

        vm_info = detect_virtual_machine_environment()
        vm_notice = VM_IMAGE_CAPTURE_BEHAVIOR_NOTICE if vm_info.get("is_vm") else None
        second_notice = (
            "Enabling the System Settings toggle is only step 1 of 2 on macOS 15+. "
            "You MUST run `autorefine.py capture macos doctor` next, click Allow if macOS shows the "
            "'requesting to bypass the system private window picker' dialog, and confirm `doctor` "
            "exits 0 before running unattended captures or saving a VM snapshot."
        )
        recovery = ""
        if not granted:
            recovery = (
                "Enable 'AutoRefineMacRecorder' in System Settings > Privacy & Security > Screen & System Audio Recording. "
                f"If the toggle is missing or permission was previously denied/expired, run "
                f"`tccutil reset ScreenCapture {bundle_id}` and re-run request-permission. {second_notice}"
            )
            if vm_notice:
                recovery = f"{recovery} VM image note: {vm_notice}"

        return {
            "granted": granted, "recorder_app": app_path, "bundle_id": bundle_id, "settings_opened": settings_opened,
            "virtual_machine": vm_info, "second_approval_notice": second_notice,
            "vm_image_notice": vm_notice, "recovery": recovery,
        }


class MacosProbeRunner:
    """macOS continuity probe build, non-destructive preflight validation, and synchronized ScreenCaptureKit capture."""

    def __init__(self, run_dir: str, recorder_app: str | None = None) -> None:
        self.run_dir = os.path.abspath(run_dir)
        self.recorder_app = recorder_app

    @classmethod
    def build_probe(
        cls, out_path: str | None = None, sdk: str = "macosx", arch: str = "arm64",
        deployment_target: str = "15.0", source_path: str | None = None, force: bool = False,
    ) -> dict[str, Any]:
        """Compile the macOS interval probe dylib and return build metadata."""
        return ProbeToolchain.compile_cached_probe(
            src=find_macos_probe_source(source_path), out_path=out_path, cache_subdir="macos-probe",
            dylib_name="AutoRefineMacContinuityProbe.dylib", sdk=sdk, arch=arch, deployment_target=deployment_target,
            min_flag=f"-mmacosx-version-min={deployment_target}",
            frameworks=("Foundation", "AppKit", "QuartzCore", "CoreGraphics"), force=force,
        )

    def _validate_preflight(
        self, case_id: str, command: list[str], probe_dylib: str | None, auto_build_probe: bool, probe_mode: str,
        app_bundle_id: str | None,
    ) -> tuple[str, dict[str, Any]]:
        """Phase 1 (strictly non-destructive): validate arguments, permissions, and build probe dylib."""
        if not command:
            raise ValueError("A target command is required after `--`.")
        if probe_mode not in ("direct", "harness", "off"):
            raise ValueError(f"Unsupported probe mode: {probe_mode}")

        resolved_app = resolve_recorder_app_path(self.recorder_app)
        if not has_screen_capture_permission(resolved_app):
            raise RuntimeError(
                f"macOS Screen Recording permission is required for '{resolved_app}' (AutoRefineMacRecorder). "
                "Grant Screen Recording permission to AutoRefineMacRecorder in System Settings > Privacy & Security > "
                "Screen & System Audio Recording, or pre-bake it into the macOS VM image."
            )

        ctx = ProbeToolchain.preflight_case_workspace(
            self.run_dir, case_id, command, probe_dylib, auto_build_probe, build_macos_probe,
            app_bundle_id=app_bundle_id, probe_mode=probe_mode,
        )
        return resolved_app, ctx

    def _build_command_env(
        self, ctx: dict[str, Any], probe_active: bool, probe_mode: str, extra_env: dict[str, str] | None
    ) -> dict[str, str]:
        cmd_env = {
            **os.environ, **(extra_env or {}),
            "AUTO_REFINE_CASE_ID": ctx["case_slug"], "AUTO_REFINE_CASE_DIR": ctx["case_dir"],
        }
        if probe_active:
            resolved_dylib = ctx["resolved_dylib"]
            assert resolved_dylib is not None
            cmd_env["AUTO_REFINE_PROBE_DYLIB"] = resolved_dylib
            cmd_env["AUTO_REFINE_PROBE_LOG"] = ctx["probe_log_path"]
            if probe_mode == "direct":
                existing_dyld = cmd_env.get("DYLD_INSERT_LIBRARIES", "").strip()
                cmd_env["DYLD_INSERT_LIBRARIES"] = f"{resolved_dylib}:{existing_dyld}" if existing_dyld else resolved_dylib
        return cmd_env

    def _run_synchronized_capture(
        self, resolved_app: str, ctx: dict[str, Any], command: list[str], cmd_env: dict[str, str],
        *, lead_in_sec: float, settle_after_sec: float, startup_timeout_sec: float,
    ) -> dict[str, Any]:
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
            rc_open, _, err_open = _run_cmd([
                "open", "-n", "-g", resolved_app, "--args", "--output", ctx["video_path"], "--control-socket", sock_path,
            ])
            if rc_open != 0:
                raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} LaunchServices open failed (rc={rc_open}, stderr={err_open!r})")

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

            record_start_media_time = float(ack_payload["frame0_media_time"])
            if not (t_before_start - 0.1 <= record_start_media_time <= t_after_start + 0.1):
                raise RuntimeError(
                    f"{NATIVE_RECORDER_BACKEND} Frame-0 timestamp {record_start_media_time} outside handshake bracket "
                    f"[{t_before_start}, {t_after_start}]"
                )
            recorder_notes["handshake"] = ack_payload

            if lead_in_sec > 0.0:
                time.sleep(lead_in_sec)

            cmd_rc = ProbeToolchain.run_case_command(command, cmd_env, ctx["test_log_path"], settle_after_sec)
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
                raise RuntimeError(f"{NATIVE_RECORDER_BACKEND} failed finalizing {ctx['video_path']}: {stop_payload!r}")
        finally:
            if not stop_completed and isinstance(recorder_pid, int) and recorder_pid > 0:
                with contextlib.suppress(OSError):
                    os.kill(recorder_pid, signal.SIGTERM)
            for sock_obj in (conn, server_sock):
                if sock_obj is not None:
                    with contextlib.suppress(OSError):
                        sock_obj.close()
            if os.path.lexists(sock_path):
                with contextlib.suppress(OSError):
                    os.unlink(sock_path)

        return {
            "cmd_rc": cmd_rc, "t_before_start": t_before_start, "record_start_media_time": record_start_media_time,
            "t_after_start": t_after_start, "t_before_stop": t_before_stop, "t_after_stop": t_after_stop,
            "recorder_notes": recorder_notes,
        }

    def record_case(
        self, case_id: str, command: list[str], *, probe_dylib: str | None = None, auto_build_probe: bool = False,
        probe_mode: str = "direct", settle_after_sec: float = 0.25, lead_in_sec: float = 0.20,
        startup_timeout_sec: float = 15.0, extra_env: dict[str, str] | None = None,
        app_bundle_id: str | None = None,
    ) -> dict[str, Any]:
        """Record one macOS UI test case into `<run_dir>/cases/<case_id>/` using `AutoRefineMacRecorder.app`."""
        resolved_app, ctx = self._validate_preflight(case_id, command, probe_dylib, auto_build_probe, probe_mode, app_bundle_id)
        ProbeToolchain.reset_case_artifacts(ctx)

        probe_active = bool(ctx["resolved_dylib"] and probe_mode != "off")
        cmd_env = self._build_command_env(ctx, probe_active, probe_mode, extra_env)
        capture = self._run_synchronized_capture(
            resolved_app, ctx, command, cmd_env,
            lead_in_sec=lead_in_sec, settle_after_sec=settle_after_sec, startup_timeout_sec=startup_timeout_sec,
        )

        case_entry = ProbeToolchain.finalize_case_recording(
            ctx=ctx, platform="macos", udid=NATIVE_RECORDER_BACKEND, cmd_rc=capture["cmd_rc"],
            probe_active=probe_active, probe_mode=probe_mode,
            probe_err_hint="Check the target app and probe forwarding from the launcher.",
            rec_meta_fields={
                "recorder": NATIVE_RECORDER_BACKEND, "recorder_app": resolved_app,
                "t_request_media_time": capture["t_before_start"],
                "record_start_media_time": capture["record_start_media_time"],
                "t_ack_media_time": capture["t_after_start"], "t_before_start": capture["t_before_start"],
                "t_after_start": capture["t_after_start"], "t_before_stop": capture["t_before_stop"],
                "t_after_stop": capture["t_after_stop"],
            },
            empty_video_detail=f"details={capture['recorder_notes']}",
        )
        return {
            "run_dir": ctx["run_abs"], "case": case_entry, "recorder": NATIVE_RECORDER_BACKEND,
            "recorder_app": resolved_app, "record_start_media_time": capture["record_start_media_time"],
        }


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

_run_cmd = ProbeToolchain.run_cmd

init_session_and_run = ProbeToolchain.init_session_and_run
load_project_config_defaults = ProbeToolchain.load_project_config_defaults
find_ios_probe_source = ProbeToolchain.find_ios_probe_source
find_macos_probe_source = ProbeToolchain.find_macos_probe_source
find_recorder_source = ProbeToolchain.find_recorder_source
check_probe_compatibility = ProbeToolchain.check_probe_compatibility

build_ios_probe = IosProbeRunner.build_probe
resolve_simulator_display_profile = IosProbeRunner.resolve_display_profile
run_ios_doctor = IosProbeRunner.run_doctor
resolve_probe_mode = IosProbeRunner.resolve_probe_mode
simctl_stderr_has_error = IosProbeRunner.simctl_stderr_has_error

resolve_expected_recorder_app_path = MacosRecorderManager.resolve_expected_app_path
resolve_expected_recorder_bundle_id = MacosRecorderManager.resolve_expected_bundle_id
resolve_recorder_app_path = MacosRecorderManager.resolve_app_path
read_bundle_id_from_app = MacosRecorderManager.read_bundle_id
resolve_recorder_bundle_id = MacosRecorderManager.resolve_bundle_id
resolve_sign_identity = MacosRecorderManager.resolve_sign_identity
resolve_notary_profile = MacosRecorderManager.resolve_notary_profile
resolve_notary_keychain = MacosRecorderManager.resolve_notary_keychain
resolve_local_env_config_path = MacosRecorderManager.resolve_local_env_config_path
load_local_env_config = MacosRecorderManager.load_local_env_config
save_local_env_config = MacosRecorderManager.save_local_env_config
parse_sha256sums_entry = MacosRecorderManager.parse_sha256sums_entry
verify_recorder_app_signature = MacosRecorderManager.verify_signature
verify_signed_app = MacosRecorderManager.verify_signed_app
check_recorder_update = MacosRecorderManager.check_update
install_bundle_atomically = MacosRecorderManager.install_bundle_atomically
build_macos_recorder_app = MacosRecorderManager.build_app
package_recorder_release = MacosRecorderManager.package_release
install_recorder_app = MacosRecorderManager.install_app
uninstall_recorder_app = MacosRecorderManager.uninstall_app
check_unlocked_desktop_session = MacosRecorderManager.check_unlocked_desktop_session
has_screen_capture_permission = MacosRecorderManager.has_screen_capture_permission
run_smoke_frame_check = MacosRecorderManager.run_smoke_frame_check
detect_virtual_machine_environment = MacosRecorderManager.detect_virtual_machine
run_doctor = MacosRecorderManager.run_doctor
request_screen_capture_permission = MacosRecorderManager.request_screen_capture_permission

build_macos_probe = MacosProbeRunner.build_probe


def record_ios_case(
    run_dir: str, case_id: str, udid: str, command: list[str], probe_dylib: str | None = None,
    auto_build_probe: bool = False, settle_after_sec: float = 0.25, probe_mode: str = "auto",
    startup_timeout_sec: float = 15.0, extra_env: dict[str, str] | None = None,
    app_bundle_id: str | None = None,
) -> dict[str, Any]:
    """Record an iOS or iPadOS Simulator test command with strict `CLOCK_UPTIME_RAW` startup handshake."""
    return IosProbeRunner(run_dir, udid=udid).record_case(
        case_id=case_id, command=command, probe_dylib=probe_dylib, auto_build_probe=auto_build_probe,
        settle_after_sec=settle_after_sec, probe_mode=probe_mode, startup_timeout_sec=startup_timeout_sec,
        extra_env=extra_env, app_bundle_id=app_bundle_id,
    )


def record_macos_case(
    run_dir: str, case_id: str, command: list[str], probe_dylib: str | None = None,
    auto_build_probe: bool = False, probe_mode: str = "direct", settle_after_sec: float = 0.25,
    lead_in_sec: float = 0.20, startup_timeout_sec: float = 15.0,
    extra_env: dict[str, str] | None = None, recorder_app: str | None = None,
    app_bundle_id: str | None = None,
) -> dict[str, Any]:
    """Record one macOS UI test case into `<run_dir>/cases/<case_id>/` using `AutoRefineMacRecorder.app`."""
    return MacosProbeRunner(run_dir, recorder_app=recorder_app).record_case(
        case_id=case_id, command=command, probe_dylib=probe_dylib, auto_build_probe=auto_build_probe,
        probe_mode=probe_mode, settle_after_sec=settle_after_sec, lead_in_sec=lead_in_sec,
        startup_timeout_sec=startup_timeout_sec, extra_env=extra_env, app_bundle_id=app_bundle_id,
    )

# ---------------------------------------------------------------------------
# Symlink-safe workspace staging (`pack` / `unpack`)
# ---------------------------------------------------------------------------

EXCLUDED_DIRS = frozenset({".git", ".auto-refine", ".auto-refine-runtime", "DerivedData", ".build", "__pycache__"})
EXCLUDED_FILES = frozenset({".DS_Store"})
_SKILL_SUBDIRS = ("scripts", "probes")
_SKILL_EXCLUDED_DIRS = frozenset({"__pycache__", ".git"})


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _add_regular_file(tf: tarfile.TarFile, real_src: str, arcname: str) -> None:
    st = os.stat(real_src)
    info = tarfile.TarInfo(name=arcname)
    info.type = tarfile.REGTYPE
    info.size = st.st_size
    info.mode = stat.S_IMODE(st.st_mode)
    info.mtime = int(st.st_mtime)
    with open(real_src, "rb") as fh:
        tf.addfile(info, fh)


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class CaptureStager:
    """Packs and safely unpacks symlink-free `.tar.gz` workspace archives."""

    @classmethod
    def _resolve_entry(cls, full_path: str, rel_path: str, real_root: str) -> tuple[str, bool, bool]:
        if os.path.islink(full_path):
            real_target = os.path.realpath(full_path)
            try:
                assert_within_real_root(real_root, real_target)
            except ValueError as exc:
                raise ValueError(f"Symlink escapes root boundary: {rel_path} -> {real_target}") from exc
            if not os.path.exists(real_target):
                raise ValueError(f"Dangling symlink inside staged root: {rel_path}")
            is_dir, is_file = os.path.isdir(real_target), os.path.isfile(real_target)
            if not (is_dir or is_file):
                raise ValueError(f"Unsupported symlink target type: {rel_path}")
            return real_target, is_dir, is_file

        mode = os.lstat(full_path).st_mode
        is_dir, is_file = stat.S_ISDIR(mode), stat.S_ISREG(mode)
        target_path = os.path.realpath(full_path) if is_dir else full_path
        return target_path, is_dir, is_file

    @classmethod
    def _walk_and_pack_tree(
        cls, tf: tarfile.TarFile, root_dir: str, real_root: str, arc_prefix: str = "",
        *, excluded_dirs: frozenset[str] = EXCLUDED_DIRS, excluded_files: frozenset[str] = EXCLUDED_FILES,
    ) -> int:
        """Recursively pack regular files under `root_dir`, dereferencing safe intra-root symlinks."""
        file_count = 0

        def _visit(current_dir: str, rel_dir: str, seen_dirs: frozenset[str]) -> None:
            nonlocal file_count
            for name in sorted(os.listdir(current_dir)):
                if name in excluded_files:
                    continue
                full_path = os.path.join(current_dir, name)
                rel_path = f"{rel_dir}/{name}" if rel_dir else name
                arcname = f"{arc_prefix}/{rel_path}" if arc_prefix else rel_path
                target_path, is_dir, is_file = cls._resolve_entry(full_path, rel_path, real_root)

                if is_dir:
                    if name not in excluded_dirs and target_path not in seen_dirs:
                        _visit(target_path, rel_path, seen_dirs | {target_path})
                elif is_file:
                    _add_regular_file(tf, target_path, arcname)
                    file_count += 1

        _visit(root_dir, "", frozenset({real_root}))
        return file_count

    @classmethod
    def validate_tar_member(cls, member: tarfile.TarInfo) -> str:
        """Validate that a tar member is a safe relative file or directory path."""
        raw_name = member.name
        if not raw_name or raw_name.startswith(("/", "\\")):
            raise ValueError(f"Unsafe absolute archive member path: {raw_name!r}")
        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
            raise ValueError(f"Unsafe non-regular archive member type: {raw_name!r}")
        if not (member.isfile() or member.isdir()):
            raise ValueError(f"Unsupported archive member type: {raw_name!r}")

        norm = posixpath.normpath(raw_name.replace("\\", "/"))
        parts = [part for part in norm.split("/") if part not in ("", ".")]
        if any(part == ".." for part in parts) or norm.startswith("/") or norm == "..":
            raise ValueError(f"Unsafe path traversal in archive member: {raw_name!r}")
        return "/".join(parts)

    @classmethod
    def pack_workspace(
        cls, repo_dir: str, out_archive: str, include_skill_root: str | None = None
    ) -> dict[str, Any]:
        """Pack `repo_dir` into a symlink-free `.tar.gz` archive at `out_archive`."""
        repo_abs = os.path.abspath(os.path.expanduser(repo_dir))
        if not os.path.isdir(repo_abs):
            raise FileNotFoundError(f"Repository directory does not exist: {repo_abs}")

        out_abs = os.path.abspath(os.path.expanduser(out_archive))
        os.makedirs(os.path.dirname(out_abs), exist_ok=True)
        tmp_out = f"{out_abs}.{os.getpid()}.tmp"
        file_count = 0
        included_skill_runtime = False

        try:
            with tarfile.open(tmp_out, mode="w:gz") as tf:
                file_count += cls._walk_and_pack_tree(tf, repo_abs, os.path.realpath(repo_abs))
                if include_skill_root:
                    skill_abs = os.path.abspath(os.path.expanduser(include_skill_root))
                    if not os.path.isdir(skill_abs):
                        raise FileNotFoundError(f"Skill root directory does not exist: {skill_abs}")
                    real_skill = os.path.realpath(skill_abs)
                    for sub_name in _SKILL_SUBDIRS:
                        sub_path = os.path.join(skill_abs, sub_name)
                        if not os.path.isdir(sub_path):
                            continue
                        file_count += cls._walk_and_pack_tree(
                            tf, sub_path, real_skill,
                            arc_prefix=f".auto-refine-runtime/{sub_name}",
                            excluded_dirs=_SKILL_EXCLUDED_DIRS,
                        )
                        included_skill_runtime = True
            os.replace(tmp_out, out_abs)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(tmp_out)
            raise

        return {
            "archive_path": out_abs, "file_count": file_count,
            "size_bytes": os.path.getsize(out_abs), "included_skill_runtime": included_skill_runtime,
        }

    @classmethod
    def unpack_workspace(cls, archive_path: str, dest_dir: str) -> dict[str, Any]:
        """Validate every member and safely unpack `archive_path` into `dest_dir`."""
        arch_abs = os.path.abspath(os.path.expanduser(archive_path))
        if not os.path.isfile(arch_abs):
            raise FileNotFoundError(f"Archive does not exist: {arch_abs}")

        dest_abs = os.path.abspath(os.path.expanduser(dest_dir))
        os.makedirs(dest_abs, exist_ok=True)
        real_dest = os.path.realpath(dest_abs)
        extracted_count = 0

        with tarfile.open(arch_abs, mode="r:*") as tf:
            validated: list[tuple[tarfile.TarInfo, str]] = []
            for member in tf.getmembers():
                rel_safe = cls.validate_tar_member(member)
                if not rel_safe:
                    continue
                target_path = os.path.abspath(os.path.join(real_dest, rel_safe))
                assert_within_real_root(real_dest, target_path)
                validated.append((member, target_path))

            for member, target_path in validated:
                if member.isdir():
                    os.makedirs(target_path, exist_ok=True)
                    continue
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                src_fh = tf.extractfile(member)
                if src_fh is None:
                    raise ValueError(f"Unable to read regular file member: {member.name!r}")
                with src_fh, open(target_path, "wb") as out_fh:
                    shutil.copyfileobj(src_fh, out_fh)
                mode = stat.S_IMODE(member.mode)
                if mode:
                    os.chmod(target_path, mode)
                extracted_count += 1

        return {"dest_dir": dest_abs, "extracted_count": extracted_count}


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

pack_workspace = CaptureStager.pack_workspace
unpack_workspace = CaptureStager.unpack_workspace

# ---------------------------------------------------------------------------
# CLI subcommand handlers (`autorefine.py capture ...`)
# ---------------------------------------------------------------------------


def build_ios_probe_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autorefine.py capture build-ios-probe",
        description=(
            "Compile the iOS and iPadOS continuity probe with Xcode. Use the ui-capture skill\n"
            "for bundled sources or provide --source. Read dylib_path and cached in\n"
            "the JSON result."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Example:\n  python3 %(prog)s --sdk iphonesimulator --arch arm64",
    )
    parser.add_argument("--out", default=None, help="Output .dylib path (defaults to cache directory).")
    parser.add_argument("--sdk", default="iphonesimulator", choices=["iphonesimulator", "iphoneos"],
                        help="Build for the Simulator (default) or a physical device.")
    parser.add_argument("--arch", default="arm64", help="Target CPU architecture (default: arm64).")
    parser.add_argument("--deployment-target", default="18.0", help="Minimum iOS or iPadOS version (default: 18.0).")
    parser.add_argument("--source", default=None, help="Optional override path to AutoRefineContinuityProbe.m.")
    parser.add_argument("--force", action="store_true", help="Rebuild even if source hash matches cache.")
    args = parser.parse_args(argv)

    result = build_ios_probe(
        out_path=args.out,
        sdk=args.sdk,
        arch=args.arch,
        deployment_target=args.deployment_target,
        source_path=args.source,
        force=args.force,
    )
    print(json.dumps(result, indent=2))
    return 0


def build_macos_probe_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autorefine.py capture build-macos-probe",
        description=(
            "Compile the macOS probe or build a signed recorder with Xcode. The\n"
            "ui-capture skill bundles the sources. The recorder requires a signing\n"
            "identity. Read dylib_path or app_path in the JSON result."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Example:\n  python3 %(prog)s --target probe --sdk macosx --arch arm64",
    )
    parser.add_argument(
        "--target",
        default="probe",
        choices=["probe", "recorder"],
        help="Build target: probe (.dylib, default) or recorder (.app bundle).",
    )
    parser.add_argument("--out", default=None, help="Write the probe here instead of the cache. For a recorder, --app-path takes precedence.")
    parser.add_argument(
        "--app-path",
        default=None,
        help=f"Output .app install path for --target recorder (env: {RECORDER_APP_ENV}).",
    )
    parser.add_argument(
        "--sign-identity",
        default=None,
        help=f"Required Apple Developer signing identity for --target recorder (env: {SIGN_IDENTITY_ENV}).",
    )
    parser.add_argument(
        "--bundle-id",
        default=None,
        help=f"CFBundleIdentifier for --target recorder (env: {RECORDER_BUNDLE_ID_ENV}).",
    )
    parser.add_argument(
        "--notary-profile",
        default=None,
        help=f"Optional keychain notary profile for --target recorder (env: {NOTARY_PROFILE_ENV}).",
    )
    parser.add_argument(
        "--notary-keychain",
        default=None,
        help=f"Optional keychain path holding --notary-profile (env: {NOTARY_KEYCHAIN_ENV}).",
    )
    parser.add_argument(
        "--package-dir",
        default=None,
        help="Optional directory to write release zip and SHA256SUMS when --target recorder is selected.",
    )
    parser.add_argument("--bundle-version", default="1", help="Set CFBundleVersion for the recorder (default: %(default)s).")
    parser.add_argument("--sdk", default="macosx", help="macOS SDK name (default: macosx).")
    parser.add_argument("--arch", default="arm64", help="Target CPU architecture (default: arm64).")
    parser.add_argument("--deployment-target", default="15.0", help="Minimum macOS version (default: 15.0).")
    parser.add_argument("--source", default=None, help="Optional override Objective-C source path.")
    parser.add_argument("--force", action="store_true", help="Rebuild even if source/config hash matches cache.")
    args = parser.parse_args(argv)

    if args.target == "recorder":
        result = build_macos_recorder_app(
            app_path=args.app_path or args.out,
            sign_identity=args.sign_identity,
            bundle_id=args.bundle_id,
            notary_profile=args.notary_profile,
            notary_keychain=args.notary_keychain,
            sdk=args.sdk,
            arch=args.arch,
            deployment_target=args.deployment_target,
            source_path=args.source,
            bundle_version=args.bundle_version,
            force=args.force,
        )
        if args.package_dir:
            result.update(package_recorder_release(result["app_path"], args.package_dir, arch=args.arch))
    else:
        result = build_macos_probe(
            out_path=args.out,
            sdk=args.sdk,
            arch=args.arch,
            deployment_target=args.deployment_target,
            source_path=args.source,
            force=args.force,
        )
    print(json.dumps(result, indent=2))
    return 0


def _add_init_session(sub: argparse._SubParsersAction, platform: str) -> None:
    p_init = add_command(
        sub, "init-session", "Allocate a run-N directory and write its run_manifest.json.",
        "Print JSON with session_dir, run_dir and run_index. Provide the destination name or project config. "
        + ("The platform defaults to macos." if platform == "macos" else "Provide the platform explicitly or in the config."),
        example=f"--task sheet-open --product Notes --platform {platform}",
    )
    p_init.add_argument("--runs-root", default=os.path.join(".auto-refine", "runs"),
                        help="Create new sessions here (default: %(default)s).")
    p_init.add_argument("--session-dir", default=None, help="Allocate the next run in an existing session.")
    p_init.add_argument("--project-config", default=None, help="Read defaults here or look up .auto-refine/config.json from the working directory.")
    p_init.add_argument("--task", required=True, help="Use this task name in the session ID.")
    p_init.add_argument("--product", default=None, help="Use this destination name instead of the configured app_name.")
    p_init.add_argument("--platform", default=None, help="Override the configured platform.")
    p_init.add_argument("--tz", default="UTC", help="Use this IANA time zone in the session ID (default: %(default)s).")
    p_init.add_argument("--device", default="", help="Label the device in the manifest. Defaults to the first configured device.")


def _add_record_case(sub: argparse._SubParsersAction, platform: str, example: str) -> argparse.ArgumentParser:
    p = add_command(
        sub, "record-case", f"Record one {platform} case through the local test queue.",
        "Replace the case recording, update run_manifest.json and print JSON with case.exit_code. "
        "A failed test exits 1. For instrumentation, supply --app-bundle-id and either --probe-dylib or --auto-build-probe. "
        "Have the driver log interactions in AUTO_REFINE_CASE_DIR/input_events.jsonl.",
        usage="%(prog)s --run-dir DIR --case-id ID [options] -- <command> [args ...]",
        example=example,
    )
    p.add_argument("--run-dir", required=True, help="Save evidence under this run-N directory.")
    p.add_argument("--case-id", required=True, help="Name the case directory under cases/. Reusing a name replaces previous evidence.")
    p.add_argument("--app-bundle-id", help="Bundle ID of the app being exercised, from the chosen build. Required with a probe.")
    return p


def _init_capture_session(parser: argparse.ArgumentParser, args: argparse.Namespace, *, platform: str) -> int:
    config = load_project_config_defaults(args.project_config)
    product = args.product or config.get("app_name")
    target = args.platform or config.get("platform")
    devices = config.get("target_devices")
    default_device = "pilot-macos27" if platform == "macos" else ""
    device = args.device or (str(devices[0]) if isinstance(devices, list) and devices else default_device)
    if platform == "macos":
        target = target or "macos"
        if not product:
            parser.error("init-session requires --product (or app_name in .auto-refine/config.json).")
    elif not product or not target:
        parser.error("init-session requires --product and --platform (or .auto-refine/config.json defaults).")

    try:
        manifest = init_session_and_run(
            runs_root=args.runs_root, task=args.task, product=str(product), platform=str(target),
            tz_name=args.tz, session_dir=args.session_dir, device=device,
        )
    except (RuntimeError, ValueError, FileNotFoundError) as exc:
        print(f"Error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2
    print(json.dumps(manifest, indent=2))
    return 0


def _queue_record_command(
    parser: argparse.ArgumentParser, args: argparse.Namespace, argv: list[str] | None, *, platform: str,
) -> list[str]:
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        kind = "test" if platform == "ios" else "target"
        parser.error(f"record-case requires a {kind} command after `--`.")
    try:
        ProbeToolchain.probe_requested(args.probe_mode, args.probe_dylib, args.auto_build_probe, args.app_bundle_id)
    except ValueError as exc:
        parser.error(str(exc))
    raw = sys.argv[1:] if argv is None else argv
    ensure_queued(
        label=f"record_{platform}_probe record-case {args.case_id}",
        argv=["capture", platform, *raw],
        script_path=os.path.join(SCRIPTS_DIR, "autorefine.py"),
    )
    return command


def ios_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autorefine.py capture ios",
        description="Prepare and record iOS or iPadOS Simulator runs.",
        epilog="Use COMMAND --help for options, diagnostic exit codes and examples.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p_doc = add_command(
        sub, "doctor", "Check Simulator capture readiness without booting a device or entering the queue.",
        "Print matching devices and diagnostics as JSON. Exit 0 means ready. Failures are 11 for Xcode "
        "or simctl, 12 for ffmpeg or ffprobe, 16 for a runtime or device and 17 for clang or the Simulator SDK.",
        example='--platform ios --device "$udid" --require-booted',
    )
    p_doc.add_argument("--platform", default="ios", choices=["ios", "ipados"], help="Select the Simulator platform (default: %(default)s).")
    p_doc.add_argument("--device", default="", help="Match a device name substring or UDID. Omit to check all devices.")
    p_doc.add_argument("--require-booted", action="store_true", default=False, help="Require a matching device that is already booted.")

    _add_init_session(sub, "ios")
    p_rec = _add_record_case(
        sub, "iOS or iPadOS Simulator",
        '--run-dir "$run_dir" --case-id inbox --udid "$udid" --app-bundle-id com.example.Notes '
        '--auto-build-probe -- xcodebuild test -scheme Notes',
    )
    p_rec.add_argument("--udid", default="booted", help="Select a Simulator UDID (default: %(default)s).")
    p_rec.add_argument("--probe-dylib", default=None, help="Use this prebuilt AutoRefineContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile or reuse the probe when --probe-dylib is absent.")
    p_rec.add_argument(
        "--probe-mode", default="auto", choices=["auto", "xcuitest", "direct", "off"],
        help="With a probe, auto selects direct for simctl launch (SIMCTL_CHILD_*) and xcuitest otherwise. "
             "Forward AUTO_REFINE_* from the test runner to the app in xcuitest mode. Use off only for visual-only cases.",
    )
    p_rec.add_argument("--settle-after", type=float, default=0.25,
                       help="Wait this many seconds after test exit before stopping video (default: %(default)s).")
    p_rec.add_argument("--startup-timeout", type=float, default=15.0,
                       help="Wait this many seconds for simctl to confirm recording (default: %(default)s).")
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Place -- before the test command and its arguments.")

    args = parser.parse_args(argv)
    if args.cmd == "doctor":
        code, report = run_ios_doctor(
            platform=args.platform,
            device=args.device,
            require_booted=args.require_booted,
        )
        print(json.dumps(report, indent=2))
        return code

    if args.cmd == "init-session":
        return _init_capture_session(parser, args, platform="ios")

    if args.cmd == "record-case":
        cmd = _queue_record_command(parser, args, argv, platform="ios")
        res = record_ios_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            udid=args.udid,
            command=cmd,
            app_bundle_id=args.app_bundle_id,
            probe_dylib=args.probe_dylib,
            auto_build_probe=args.auto_build_probe,
            settle_after_sec=args.settle_after,
            probe_mode=args.probe_mode,
            startup_timeout_sec=args.startup_timeout,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1

    return 1


def build_macos_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autorefine.py capture macos",
        description="Prepare a macOS host, manage its recorder and record test runs.",
        epilog="Use COMMAND --help for options, diagnostic exit codes and examples.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    _add_init_session(sub, "macos")
    p_rec = _add_record_case(
        sub, "macOS",
        '--run-dir "$run_dir" --case-id inbox --app-bundle-id com.example.Notes '
        '--probe-mode harness --auto-build-probe -- python3 drive_app.py',
    )
    p_rec.add_argument("--probe-dylib", default=None, help="Use this prebuilt AutoRefineMacContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile or reuse the probe when --probe-dylib is absent.")
    p_rec.add_argument(
        "--probe-mode", default="direct", choices=["direct", "harness", "off"],
        help="With a probe, direct (default) injects DYLD_INSERT_LIBRARIES into the command. "
             "Use harness for drivers that forward AUTO_REFINE_PROBE_DYLIB and AUTO_REFINE_PROBE_LOG to the app. "
             "Use off only for visual-only cases.",
    )
    p_rec.add_argument("--settle-after", type=float, default=0.25,
                       help="Wait this many seconds after command exit before stopping video (default: %(default)s).")
    p_rec.add_argument("--lead-in", type=float, default=0.20,
                       help="Wait this many seconds after recording starts before launching the command (default: %(default)s).")
    p_rec.add_argument("--startup-timeout-sec", type=float, default=15.0,
                       help="Limit the wait for the recorder's first frame in seconds (default: %(default)s).")
    recorder_help = f"Use the signed recorder bundle at this path (overrides {RECORDER_APP_ENV})."
    p_rec.add_argument("--recorder-app", default=None, help=recorder_help)
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Place -- before the app or driver command and its arguments.")

    p_doc = add_command(
        sub, "doctor", "Check macOS recording readiness and capture one test frame without changing setup.",
        "Read checks, host_id and remediation in the JSON result. Exit 0 means ready. Failures are "
        "11 for a missing recorder, 12 for signature or quarantine, 13 for a duplicate recorder, "
        "14 for a locked desktop, 15 for permission or consent, 16 for media tools and 17 for probe compatibility.",
        example='--check-probe-compat --target-app "$app_path"',
    )
    p_doc.add_argument("--recorder-app", default=None, help=recorder_help)
    p_doc.add_argument("--require-release-signature", action="store_true",
                       help="Also require notarization and Gatekeeper approval for a distributed build.")
    p_doc.add_argument("--smoke-timeout-sec", type=float, default=2.5,
                       help="Limit the one-frame check in seconds (default: %(default)s).")
    p_doc.add_argument("--check-update", action="store_true", help="Report release availability without affecting the exit code.")
    p_doc.add_argument("--check-probe-compat", action="store_true", help="Also check clang, SIP and Hardened Runtime compatibility.")
    p_doc.add_argument("--target-app", default=None, help="Inspect this .app bundle when --check-probe-compat is set.")

    app_path_help = f"Override the recorder path ({RECORDER_APP_ENV} or {DEFAULT_RECORDER_APP_PATH})."
    config_help = f"Override the host settings path ({LOCAL_ENV_CONFIG_ENV} or {LOCAL_ENV_CONFIG_PATH})."
    p_inst = add_command(
        sub, "install-recorder", "Install or replace the signed macOS recorder.",
        "Use at most one of --from-archive, --from-app and --release-url. The default downloads the latest "
        "release. The installer clears quarantine on the staged bundle, verifies its signature and prints "
        "the installation path and verification results as JSON.",
        example='--from-archive AutoRefineMacRecorder-macos-arm64.zip --sha256 "$digest"',
    )
    p_inst.add_argument("--app-path", default=None, help=app_path_help)
    p_inst.add_argument("--from-archive", default=None, help="Import a local release ZIP. Supply --sha256 to verify its digest.")
    p_inst.add_argument("--from-app", default=None, help="Import an existing signed .app bundle.")
    p_inst.add_argument("--release-url", default=None, help=f"Download this ZIP URL instead of {RELEASE_URL_ENV} or the latest release.")
    p_inst.add_argument("--sha256", default=None, help="Verify this hexadecimal archive digest instead of downloading checksums.")
    p_inst.add_argument("--sha256-url", default=None, help=f"Fetch SHA256SUMS for a download here (overrides {RELEASE_SHA256SUMS_URL_ENV}).")
    p_inst.add_argument("--allow-dev-signed", action="store_true",
                        help="Accept a valid developer signature without requiring release notarization and Gatekeeper approval.")
    p_inst.add_argument("--remove-legacy-applications", action="store_true",
                        help=f"Delete the duplicate {LEGACY_APPLICATIONS_APP_PATH} after installing elsewhere.")

    p_uninst = add_command(
        sub, "uninstall-recorder", "Stop recorder processes and remove the recorder bundle and cache.",
        "Print removed and retained paths as JSON. The default keeps the host configuration.",
        example="--dry-run",
    )
    p_uninst.add_argument("--app-path", default=None, help=app_path_help)
    p_uninst.add_argument("--config", default=None, help=config_help)
    p_uninst.add_argument("--cache-dir", default=None, help="Delete this cache directory tree (default: ~/.cache/auto-refine).")
    p_uninst.add_argument("--purge-config", action="store_true", help="Also delete the machine-local configuration.")
    p_uninst.add_argument("--dry-run", action="store_true", help="Preview affected paths without stopping processes or deleting files.")

    p_upd = add_command(
        sub, "check-update", "Compare the installed recorder with the latest release without installing it.",
        "Inspect checked in the JSON output. Network failures return checked=false and still exit 0.",
        example="--timeout-sec 3",
    )
    p_upd.add_argument("--recorder-app", default=None, help=recorder_help)
    p_upd.add_argument("--timeout-sec", type=float, default=3.0, help="Limit the release query in seconds (default: %(default)s, minimum 0.1).")

    p_compat = add_command(
        sub, "check-probe-compat", "Check whether the macOS continuity probe can run.",
        "Review the JSON compatibility result for clang, SIP and Hardened Runtime. Exit 17 means incompatible.",
        example='--target-app "$app_path"',
    )
    p_compat.add_argument("--target-app", default=None, help="Check compatibility with this .app bundle.")

    p_req = add_command(
        sub, "request-permission", "Ask macOS to register the recorder for Screen Recording.",
        "Print the grant state as JSON. Only the user can grant consent. Exit 15 means approval is still "
        "needed. Run doctor after approval to verify live capture.",
        example="--no-open-settings",
    )
    p_req.add_argument("--recorder-app", default=None, help=recorder_help)
    p_req.add_argument("--no-open-settings", action="store_true", help="Skip opening System Settings if the request is denied.")

    p_env = add_command(
        sub, "env-config", "Read or update the machine-local macOS execution settings.",
        "Print JSON without writing when no update options are given. Updates are keyed by mode, provider, "
        "target and OS version. Setting --mode replaces those target details.",
        example="--show",
    )
    p_env.add_argument("--config", default=None, help=config_help)
    p_env.add_argument("--show", action="store_true", help="Display the saved preferences. Use alone for a read-only check.")
    p_env.add_argument("--mode", choices=["local", "isolated-vm", "physical-mac"], default=None,
                       help="Select the execution environment. Supply its provider, target and OS version together.")
    p_env.add_argument("--provider", default=None, help="Name the VM or host provider.")
    p_env.add_argument("--target", default=None, help="Identify the VM or physical host.")
    p_env.add_argument("--os-version", default=None, help="Record the target macOS version.")
    p_env.add_argument("--doctor-status", default=None, help="Save the latest doctor result for this target.")
    p_env_decline = p_env.add_mutually_exclusive_group()
    p_env_decline.add_argument("--decline-vm", action="store_true", help="Remember that the user declined VM recommendations.")
    p_env_decline.add_argument("--clear-vm-decline", action="store_true", help="Clear the saved decision about VM recommendations.")
    return parser


def macos_cli_main(argv: list[str] | None = None) -> int:
    parser = build_macos_cli_parser()
    args = parser.parse_args(argv)

    if args.cmd == "init-session":
        return _init_capture_session(parser, args, platform="macos")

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
        print(
            json.dumps(
                install_recorder_app(
                    app_path=args.app_path,
                    from_archive=args.from_archive,
                    from_app=args.from_app,
                    release_url=args.release_url,
                    sha256=args.sha256,
                    sha256_url=args.sha256_url,
                    allow_dev_signed=args.allow_dev_signed,
                    remove_legacy_applications=args.remove_legacy_applications,
                ),
                indent=2,
            )
        )
        return 0
    if args.cmd == "uninstall-recorder":
        print(
            json.dumps(
                uninstall_recorder_app(
                    app_path=args.app_path,
                    config_path=args.config,
                    cache_dir=args.cache_dir,
                    purge_config=args.purge_config,
                    dry_run=args.dry_run,
                ),
                indent=2,
            )
        )
        return 0
    if args.cmd == "check-update":
        print(json.dumps(check_recorder_update(app_path=args.recorder_app, timeout_sec=args.timeout_sec), indent=2))
        return 0
    if args.cmd == "check-probe-compat":
        info = check_probe_compatibility(target_app=args.target_app)
        print(json.dumps(info, indent=2))
        return 0 if info["compatible"] else EXIT_PROBE_COMPAT
    if args.cmd == "request-permission":
        info = request_screen_capture_permission(recorder_app=args.recorder_app, open_settings=not args.no_open_settings)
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
        cmd = _queue_record_command(parser, args, argv, platform="macos")
        res = record_macos_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            command=cmd,
            app_bundle_id=args.app_bundle_id,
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


def stage_cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autorefine.py capture",
        description="Pack and safely unpack symlink-free workspace archives for external test offload."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pack = add_command(
        sub, "pack", "Pack a working tree for a separate capture host.",
        "Write a symlink-free tar.gz and print the archive path, file count and size as JSON. "
        "Skip .git, .auto-refine, .auto-refine-runtime, DerivedData, .build and Python caches. "
        "Invalid paths or archive errors exit 2.",
        example='--repo "$PWD" --out "$archive" --include-skill-root "$skill_root"',
    )
    p_pack.add_argument("--repo", required=True, help="Read files from this repository working tree.")
    p_pack.add_argument("--out", required=True, help="Write or replace this .tar.gz file outside the working tree.")
    p_pack.add_argument("--include-skill-root", default=None,
                        help="Bundle scripts/ and probes/ from this skill root under .auto-refine-runtime/.")

    p_unpack = add_command(
        sub, "unpack", "Validate and extract a staged workspace archive.",
        "Check members before writing. Links and unsafe paths exit 2. Print dest_dir and extracted_count as JSON.",
        example='--archive "$archive" --dest "$guest_work"',
    )
    p_unpack.add_argument("--archive", required=True, help="Read the tar.gz created by capture pack.")
    p_unpack.add_argument("--dest", required=True, help="Extract here. Existing files at matching paths will be overwritten.")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "pack":
            res = pack_workspace(
                repo_dir=args.repo,
                out_archive=args.out,
                include_skill_root=args.include_skill_root,
            )
            print(json.dumps(res, indent=2))
            return 0
        if args.cmd == "unpack":
            res = unpack_workspace(archive_path=args.archive, dest_dir=args.dest)
            print(json.dumps(res, indent=2))
            return 0
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"[stage-workspace] error: {exc}", file=sys.stderr)
        return 2
    return 2

def cli_main(argv: list[str] | None = None) -> int:
    """Entrypoint for `autorefine.py capture ...`."""
    raw = list(sys.argv[1:] if argv is None else argv)
    help_text = (
        "usage: autorefine.py capture <subcommand> [options]\n\n"
        "Capture, probe build, workspace staging, slicing, and integrity checks:\n"
        "  build-ios-probe    Build the continuity probe for iOS and iPadOS\n"
        "  build-macos-probe  Build macOS probe dylib or signed recorder app\n"
        "  ios                Manage iOS and iPadOS Simulator runs with doctor, init-session, record-case\n"
        "  macos              Manage macOS doctor, recorder install/config, init-session, record-case\n"
        "  pack               Pack symlink-free workspace .tar.gz archive\n"
        "  unpack             Safely unpack staged .tar.gz archive\n"
        "  slice              Slice recorded video into fixed-FPS frames and audit_plan.json\n"
        "  check-inputs       Verify recorded input_events.jsonl against probe logs\n"
        "  check-stale        Verify final video frame freshness against settle screenshot\n\n"
        "Append --help to a command for examples. Use ios --help or macos --help for platform commands.\n"
        "Run probe builds from ui-capture for bundled Objective-C sources.\n"
    )
    if not raw or raw[0] in ("-h", "--help"):
        print(help_text)
        return 0
    subcmd, rest = raw[0], raw[1:]
    if subcmd == "build-ios-probe":
        return build_ios_probe_cli_main(rest)
    if subcmd == "build-macos-probe":
        return build_macos_probe_cli_main(rest)
    if subcmd in ("ios", "macos"):
        try:
            return ios_cli_main(rest) if subcmd == "ios" else macos_cli_main(rest)
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    if subcmd in ("pack", "unpack"):
        return stage_cli_main([subcmd, *rest])
    if subcmd == "slice":
        from _autorefine.slicer import slice_cli_main
        return slice_cli_main(rest)
    if subcmd in ("check-inputs", "check-stale"):
        from _autorefine.slicer import integrity_cli_main
        return integrity_cli_main([subcmd, *rest])
    print(f"Error: unknown capture subcommand '{subcmd}'.\n\n{help_text}", file=sys.stderr)
    return 2
