"""Download, quarantine clearance, signature verification, atomic installation, and uninstall of `AutoRefineMacRecorder.app`."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from typing import Any
import urllib.error
import urllib.request

from _autorefine.capture.macos_env import resolve_local_env_config_path
from _autorefine.capture.macos_probe_build import install_bundle_atomically
from _autorefine.capture.macos_signature import (
    DEFAULT_RELEASE_ARCHIVE_URL,
    DEFAULT_RELEASE_SHA256SUMS_URL,
    LEGACY_APPLICATIONS_APP_PATH,
    RELEASE_SHA256SUMS_URL_ENV,
    RELEASE_URL_ENV,
    compute_file_sha256,
    parse_sha256sums_entry,
    resolve_expected_recorder_app_path,
    verify_recorder_app_signature,
)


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
