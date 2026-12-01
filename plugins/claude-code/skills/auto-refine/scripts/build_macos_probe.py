#!/usr/bin/env python3
"""
Compile and cache the macOS interaction and animation interval probe dylib.

Builds `core/probes/macos/AutoRefineMacContinuityProbe.m` into a Mach-O
dynamic library suitable for `DYLD_INSERT_LIBRARIES` on macOS targets, caching
by source SHA-256, SDK, architecture, and deployment target.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
DEFAULT_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacContinuityProbe.m")
DEFAULT_RECORDER_SOURCE = os.path.join(SKILL_ROOT, "probes", "macos", "AutoRefineMacRecorder.m")


def find_probe_source(source_path: str | None = None) -> str:
    """Resolve the Objective-C macOS probe source path from plugin or repo root."""
    if source_path:
        path = os.path.abspath(source_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"macOS probe source not found: {path}")
        return path
    candidates = [
        DEFAULT_SOURCE,
        os.path.join(SKILL_ROOT, "core", "probes", "macos", "AutoRefineMacContinuityProbe.m"),
    ]
    for cand in candidates:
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
    candidates = [
        DEFAULT_RECORDER_SOURCE,
        os.path.join(SKILL_ROOT, "core", "probes", "macos", "AutoRefineMacRecorder.m"),
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    raise FileNotFoundError(f"Unable to locate AutoRefineMacRecorder.m under {SKILL_ROOT}")


def compute_source_sha256(path: str) -> str:
    """Compute hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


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
        default_dir = os.path.join(
            os.path.expanduser("~"),
            ".cache",
            "auto-refine",
            "macos-probe",
            f"{sdk}-{arch}",
        )
        out_path = os.path.join(default_dir, "AutoRefineMacContinuityProbe.dylib")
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
    sdk_path = subprocess.check_output(
        ["xcrun", "--sdk", sdk, "--show-sdk-path"],
        text=True,
    ).strip()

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


def build_macos_recorder(
    out_path: str | None = None,
    sdk: str = "macosx",
    arch: str = "arm64",
    deployment_target: str = "15.0",
    source_path: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Compile the native ScreenCaptureKit Frame-0 handshake recorder CLI and return build metadata."""
    src = find_recorder_source(source_path)
    src_hash = compute_source_sha256(src)
    cache_key = f"rec:{sdk}:{arch}:{deployment_target}:{src_hash}"

    if out_path is None:
        default_dir = os.path.join(
            os.path.expanduser("~"),
            ".cache",
            "auto-refine",
            "macos-probe",
            f"{sdk}-{arch}",
        )
        out_path = os.path.join(default_dir, "AutoRefineMacRecorder")
    else:
        out_path = os.path.abspath(out_path)

    stamp_path = out_path + ".sha256"
    if not force and os.path.isfile(out_path) and os.path.isfile(stamp_path):
        with open(stamp_path, "r", encoding="utf-8") as fh:
            recorded = fh.read().strip()
        if recorded == cache_key:
            return {
                "binary_path": out_path,
                "source_path": src,
                "sdk": sdk,
                "arch": arch,
                "deployment_target": deployment_target,
                "sha256": src_hash,
                "cached": True,
            }

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    sdk_path = subprocess.check_output(
        ["xcrun", "--sdk", sdk, "--show-sdk-path"],
        text=True,
    ).strip()

    cmd = [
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
        out_path,
    ]
    subprocess.check_call(cmd)
    subprocess.check_call(["codesign", "--force", "--sign", "-", "--timestamp=none", out_path])

    with open(stamp_path, "w", encoding="utf-8") as fh:
        fh.write(cache_key + "\n")

    return {
        "binary_path": out_path,
        "source_path": src,
        "sdk": sdk,
        "arch": arch,
        "deployment_target": deployment_target,
        "sha256": src_hash,
        "cached": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build macOS interaction and animation interval probe dylib.")
    parser.add_argument("--out", default=None, help="Output .dylib path (defaults to cache directory).")
    parser.add_argument("--sdk", default="macosx", help="macOS SDK name (default: macosx).")
    parser.add_argument("--arch", default="arm64", help="Target CPU architecture (default: arm64).")
    parser.add_argument("--deployment-target", default="15.0", help="Minimum macOS version (default: 15.0).")
    parser.add_argument("--source", default=None, help="Optional override path to AutoRefineMacContinuityProbe.m.")
    parser.add_argument("--force", action="store_true", help="Rebuild even if source hash matches cache.")
    args = parser.parse_args()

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


if __name__ == "__main__":
    sys.exit(main())
