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


def _infer_case_id(round_dir: str, src_path: str) -> str | None:
    """Extract `<case_id>` when `src_path` resides under `slices/<case_id>/` or `cases/<case_id>/`."""
    rel = os.path.relpath(os.path.abspath(src_path), os.path.abspath(round_dir))
    parts = rel.split(os.sep)
    if len(parts) >= 3 and parts[0] in ("slices", "cases") and parts[1] not in ("", ".", ".."):
        return parts[1]
    return None


def _infer_window_subdir(round_dir: str, src_path: str) -> str | None:
    """Extract `<window>` subdirectory when `src_path` resides under `slices/<case_id>/<window>/...`."""
    rel = os.path.relpath(os.path.abspath(src_path), os.path.abspath(round_dir))
    parts = rel.split(os.sep)
    if len(parts) >= 4 and parts[0] == "slices" and parts[2] not in ("", ".", ".."):
        return parts[2]
    return None


def _find_source_frame(round_dir: str, rel_or_name: str) -> tuple[str | None, list[str]]:
    """
    Locate a frame to archive under `round_dir` (`<rel>`, `slices/`, `cases/`,
    `frames/raw/`, `frames/selected/`) and return `(resolved_path, searched_candidates)`.
    """
    candidates: list[str] = []
    direct_rels = (
        rel_or_name,
        os.path.join("slices", rel_or_name),
        os.path.join("cases", rel_or_name),
        os.path.join("frames", "raw", rel_or_name),
        os.path.join("frames", "selected", rel_or_name),
    )
    for rel in direct_rels:
        cand = os.path.normpath(os.path.join(round_dir, rel))
        if cand not in candidates:
            candidates.append(cand)
        if os.path.isfile(cand):
            return (cand, candidates)

    target_name = os.path.basename(rel_or_name)
    slices_dir = os.path.join(round_dir, "slices")
    if os.path.isdir(slices_dir):
        if slices_dir not in candidates:
            candidates.append(slices_dir)
        for root, _, files in os.walk(slices_dir):
            if target_name in files:
                return (os.path.join(root, target_name), candidates)

    cases_dir = os.path.join(round_dir, "cases")
    if os.path.isdir(cases_dir):
        for cid in sorted(os.listdir(cases_dir)):
            case_frames = os.path.join(cases_dir, cid, "frames")
            if os.path.isdir(case_frames):
                cand_cf = os.path.join(case_frames, target_name)
                candidates.append(cand_cf)
                if os.path.isfile(cand_cf):
                    return (cand_cf, candidates)
        cand_pattern = os.path.join(cases_dir, "*", "frames", target_name)
        if cand_pattern not in candidates:
            candidates.append(cand_pattern)

    return (None, candidates)


def archive_and_prune(
    base_dir: str,
    keep_specs: list[str],
    prune_prefixes: list[str],
    prune_rounds: list[str] | None = None,
    allow_missing: bool = False,
    prune_videos: bool = False,
    preserve_window_dirs: bool = False,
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
            src, searched = _find_source_frame(round_dir, fn)
            if src is not None:
                base = os.path.basename(fn)
                case_id = _infer_case_id(round_dir, src)
                win_subdir = _infer_window_subdir(round_dir, src) if preserve_window_dirs else None
                if case_id and win_subdir:
                    target_dir = os.path.join(audited_dir, case_id, win_subdir)
                    os.makedirs(target_dir, exist_ok=True)
                    dst = os.path.join(target_dir, base)
                elif case_id:
                    case_dir = os.path.join(audited_dir, case_id)
                    os.makedirs(case_dir, exist_ok=True)
                    dst = os.path.join(case_dir, base)
                else:
                    dst = os.path.join(audited_dir, base)
                shutil.copy2(src, dst)
                archived.append(dst)
            else:
                missing.append(f"{fn} (searched: {', '.join(searched)})")

    if missing and not allow_missing:
        return {
            "aborted": True,
            "archived_count": len(archived),
            "missing_count": len(missing),
            "missing": missing,
            "pruned_dirs": [],
            "pruned_videos": [],
            "reclaimed_mb": 0.0,
        }

    exact_rounds = set(prune_rounds or [])
    pruned_dirs: list[str] = []
    pruned_videos: list[str] = []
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
            for rel in (os.path.join("frames", "raw"), os.path.join("frames", "selected"), "frames", "slices"):
                target = os.path.join(round_path, rel)
                if os.path.isdir(target):
                    reclaimed_bytes += dir_size_bytes(target)
                    shutil.rmtree(target)
                    pruned_dirs.append(target)

            cases_root = os.path.join(round_path, "cases")
            if os.path.isdir(cases_root):
                for cid in sorted(os.listdir(cases_root)):
                    case_dir = os.path.join(cases_root, cid)
                    if not os.path.isdir(case_dir):
                        continue
                    case_frames = os.path.join(case_dir, "frames")
                    if os.path.isdir(case_frames):
                        reclaimed_bytes += dir_size_bytes(case_frames)
                        shutil.rmtree(case_frames)
                        pruned_dirs.append(case_frames)
                    if prune_videos:
                        vid_path = os.path.join(case_dir, "video.mp4")
                        if os.path.isfile(vid_path):
                            try:
                                reclaimed_bytes += os.path.getsize(vid_path)
                            except OSError:
                                pass
                            os.remove(vid_path)
                            pruned_videos.append(vid_path)

    return {
        "aborted": False,
        "archived_count": len(archived),
        "missing_count": len(missing),
        "missing": missing,
        "pruned_dirs": pruned_dirs,
        "pruned_videos": pruned_videos,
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


if __name__ == "__main__":
    sys.exit(main())
