#!/usr/bin/env python3
"""
Archive verified audited PNG frames into `<round>/audited/` and prune large
unselected `frames/raw/` and `frames/selected/` dumps after a wave commits.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

MISSING_FRAME_EXIT_CODE = 2


def dir_size_bytes(path: str) -> int:
    """Compute recursive directory size in bytes."""
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _matches_prefix(entry: str, prefix: str) -> bool:
    return entry == prefix or entry.startswith(f"{prefix}_") or entry.startswith(f"{prefix}-")


def _find_source_frame(round_dir: str, rel_or_name: str) -> str | None:
    """Locate a frame to archive under raw/, selected/, slices/, or round root."""
    direct = os.path.join(round_dir, rel_or_name)
    if os.path.isfile(direct):
        return direct
    for rel_base in (os.path.join("frames", "raw"), os.path.join("frames", "selected"), "slices"):
        cand = os.path.join(round_dir, rel_base, rel_or_name)
        if os.path.isfile(cand):
            return cand
    slices_dir = os.path.join(round_dir, "slices")
    if os.path.isdir(slices_dir):
        target_name = os.path.basename(rel_or_name)
        for root, _, files in os.walk(slices_dir):
            if target_name in files:
                return os.path.join(root, target_name)
    return None


def archive_and_prune(
    base_dir: str,
    keep_specs: list[str],
    prune_prefixes: list[str],
    prune_rounds: list[str] | None = None,
    allow_missing: bool = False,
) -> dict[str, object]:
    """Copy `--keep` frames to `audited/`, aborting before pruning if any are missing."""
    archived: list[str] = []
    missing: list[str] = []

    for spec in keep_specs:
        if ":" not in spec:
            raise ValueError(f"Invalid --keep spec '{spec}'; expected <round_dir>:<f1,f2,...>")
        round_name, files_csv = spec.split(":", 1)
        round_dir = os.path.join(base_dir, round_name)
        audited_dir = os.path.join(round_dir, "audited")
        os.makedirs(audited_dir, exist_ok=True)
        for fn in [x.strip() for x in files_csv.split(",") if x.strip()]:
            src = _find_source_frame(round_dir, fn)
            if src is not None:
                dst = os.path.join(audited_dir, os.path.basename(fn))
                shutil.copy2(src, dst)
                archived.append(dst)
            else:
                missing.append(os.path.join(round_dir, "frames", "raw", fn))

    if missing and not allow_missing:
        return {
            "aborted": True,
            "archived_count": len(archived),
            "missing_count": len(missing),
            "missing": missing,
            "pruned_dirs": [],
            "reclaimed_mb": 0.0,
        }

    exact_rounds = set(prune_rounds or [])
    pruned_dirs: list[str] = []
    reclaimed_bytes = 0
    if os.path.isdir(base_dir) and (prune_prefixes or exact_rounds):
        for entry in sorted(os.listdir(base_dir)):
            matches_exact = entry in exact_rounds
            matches_prefix = any(_matches_prefix(entry, prefix) for prefix in prune_prefixes)
            if not (matches_exact or matches_prefix):
                continue
            round_path = os.path.join(base_dir, entry)
            if not os.path.isdir(round_path):
                continue
            for rel in (os.path.join("frames", "raw"), os.path.join("frames", "selected"), "slices"):
                target = os.path.join(round_path, rel)
                if os.path.isdir(target):
                    reclaimed_bytes += dir_size_bytes(target)
                    shutil.rmtree(target)
                    pruned_dirs.append(target)

    return {
        "aborted": False,
        "archived_count": len(archived),
        "missing_count": len(missing),
        "missing": missing,
        "pruned_dirs": pruned_dirs,
        "reclaimed_mb": round(reclaimed_bytes / (1024 * 1024), 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Archive audited frames and prune raw dumps.")
    parser.add_argument("--base-dir", required=True, help="Root directory containing round subdirectories.")
    parser.add_argument(
        "--keep",
        action="append",
        default=[],
        help="Repeatable archive rule: <round_dir>:<frame_00010.png,frame_00025.png>",
    )
    parser.add_argument(
        "--prune-prefixes",
        default="",
        help="Comma-separated directory name prefixes (boundary-matched) to prune.",
    )
    parser.add_argument(
        "--prune-rounds",
        default="",
        help="Comma-separated exact round directory names whose raw/selected dumps should be deleted.",
    )
    parser.add_argument(
        "--allow-missing",
        action="store_true",
        help="Still prune raw directories even if one or more --keep files are missing.",
    )
    args = parser.parse_args()

    prefixes = [p.strip() for p in args.prune_prefixes.split(",") if p.strip()]
    rounds = [r.strip() for r in args.prune_rounds.split(",") if r.strip()]
    result = archive_and_prune(
        args.base_dir,
        args.keep,
        prefixes,
        prune_rounds=rounds,
        allow_missing=args.allow_missing,
    )
    print(json.dumps(result, indent=2))
    return MISSING_FRAME_EXIT_CODE if result.get("aborted") else 0


if __name__ == "__main__":
    sys.exit(main())
