"""Compile and cache the iOS interaction and animation interval probe dylib."""

from __future__ import annotations

import os
import subprocess
from typing import Any

from _autorefine.common.hashing import sha256_file as compute_source_sha256

SCRIPTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SKILL_ROOT = os.path.abspath(os.path.join(SCRIPTS_DIR, ".."))
DEFAULT_SOURCE = os.path.join(SKILL_ROOT, "probes", "ios", "AutoRefineContinuityProbe.m")


def find_probe_source(source_path: str | None = None) -> str:
    """Resolve the Objective-C probe source path from plugin or repo root."""
    if source_path:
        path = os.path.abspath(source_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Probe source not found: {path}")
        return path
    candidates = [
        DEFAULT_SOURCE,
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
    src = find_probe_source(source_path)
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
