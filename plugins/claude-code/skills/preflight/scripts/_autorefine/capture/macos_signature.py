"""macOS recorder constants, path resolution, code-signature checks, and release update checks."""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
from typing import Any
import urllib.request

from _autorefine.common.hashing import sha256_file as compute_file_sha256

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
