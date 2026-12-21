"""Compile and cache macOS continuity probe dylib and signed `AutoRefineMacRecorder.app` bundle."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import tempfile
from typing import Any

from _autorefine.common.hashing import sha256_file as compute_source_sha256

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SKILL_ROOT = os.path.abspath(os.path.join(SCRIPTS_DIR, ".."))
DEFAULT_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacContinuityProbe.m")
DEFAULT_RECORDER_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacRecorder.m")

DEFAULT_RECORDER_APP_PATH = os.path.join(
    "~",
    "Library",
    "Application Support",
    "AutoRefine",
    "AutoRefineMacRecorder.app",
)
DEFAULT_RECORDER_BUNDLE_ID = "com.wezzard-design.auto-refine.mac.recorder"
RECORDER_APP_ENV = "AUTO_REFINE_MAC_RECORDER_APP"
RECORDER_BUNDLE_ID_ENV = "AUTO_REFINE_MAC_RECORDER_BUNDLE_ID"
SIGN_IDENTITY_ENV = "AUTO_REFINE_MAC_SIGN_IDENTITY"
NOTARY_PROFILE_ENV = "AUTO_REFINE_MAC_NOTARY_PROFILE"
NOTARY_KEYCHAIN_ENV = "AUTO_REFINE_MAC_NOTARY_KEYCHAIN"


def find_probe_source(source_path: str | None = None) -> str:
    """Resolve the Objective-C macOS probe source path from plugin or repo root."""
    if source_path:
        path = os.path.abspath(source_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"macOS probe source not found: {path}")
        return path
    for cand in (DEFAULT_SOURCE, os.path.join(SKILL_ROOT, "core", "probes", "macos", "AutoRefineMacContinuityProbe.m")):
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
    src = find_probe_source(source_path)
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


def resolve_recorder_app_path(app_path: str | None = None) -> str:
    raw = (app_path or "").strip() or os.environ.get(RECORDER_APP_ENV, "").strip() or DEFAULT_RECORDER_APP_PATH
    return os.path.abspath(os.path.expanduser(raw))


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
    resolved_app = resolve_recorder_app_path(app_path)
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
