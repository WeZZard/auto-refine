"""Command-line interface for building the macOS continuity probe dylib and `AutoRefineMacRecorder.app` bundle."""

from __future__ import annotations

import argparse
import json

from _autorefine.capture.macos_probe_build import (
    NOTARY_KEYCHAIN_ENV,
    NOTARY_PROFILE_ENV,
    RECORDER_APP_ENV,
    RECORDER_BUNDLE_ID_ENV,
    SIGN_IDENTITY_ENV,
    build_macos_probe,
    build_macos_recorder_app,
    package_recorder_release,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build macOS continuity probe dylib or signed AutoRefineMacRecorder.app bundle."
    )
    parser.add_argument(
        "--target",
        default="probe",
        choices=["probe", "recorder"],
        help="Build target: probe (.dylib, default) or recorder (.app bundle).",
    )
    parser.add_argument("--out", default=None, help="Output .dylib path for --target probe.")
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
    parser.add_argument("--bundle-version", default="1", help="CFBundleVersion string for --target recorder.")
    parser.add_argument("--sdk", default="macosx", help="macOS SDK name (default: macosx).")
    parser.add_argument("--arch", default="arm64", help="Target CPU architecture (default: arm64).")
    parser.add_argument("--deployment-target", default="15.0", help="Minimum macOS version (default: 15.0).")
    parser.add_argument("--source", default=None, help="Optional override Objective-C source path.")
    parser.add_argument("--force", action="store_true", help="Rebuild even if source/config hash matches cache.")
    args = parser.parse_args()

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
