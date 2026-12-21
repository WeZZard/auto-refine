"""Command-line interface for compiling and caching the iOS continuity probe dylib."""

from __future__ import annotations

import argparse
import json

from _autorefine.capture.ios_probe_build import build_ios_probe


def main() -> int:
    parser = argparse.ArgumentParser(description="Build iOS interaction and animation interval probe dylib.")
    parser.add_argument("--out", default=None, help="Output .dylib path (defaults to cache directory).")
    parser.add_argument("--sdk", default="iphonesimulator", choices=["iphonesimulator", "iphoneos"])
    parser.add_argument("--arch", default="arm64", help="Target CPU architecture (default: arm64).")
    parser.add_argument("--deployment-target", default="18.0", help="Minimum iOS version (default: 18.0).")
    parser.add_argument("--source", default=None, help="Optional override path to AutoRefineContinuityProbe.m.")
    parser.add_argument("--force", action="store_true", help="Rebuild even if source hash matches cache.")
    args = parser.parse_args()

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
