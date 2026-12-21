"""Command-line interface for archiving audited PNG frames and pruning raw dumps."""

from __future__ import annotations

import argparse
import json

from _autorefine.capture.archive import MISSING_FRAME_EXIT_CODE, archive_and_prune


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
    parser.add_argument(
        "--prune-videos",
        action="store_true",
        help="Also delete `cases/<case_id>/video.mp4` inside pruned rounds after archiving.",
    )
    parser.add_argument(
        "--preserve-window-dirs",
        action="store_true",
        help="Preserve `<window>` subdirectories under `audited/<case_id>/<window>/` when archiving from `slices/`.",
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
        prune_videos=args.prune_videos,
        preserve_window_dirs=args.preserve_window_dirs,
    )
    print(json.dumps(result, indent=2))
    return MISSING_FRAME_EXIT_CODE if result.get("aborted") else 0
