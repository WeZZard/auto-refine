"""Command-line interface for symlink-safe workspace archive packing and unpacking."""

from __future__ import annotations

import argparse
import json
import sys
import tarfile

from _autorefine.capture.staging import pack_workspace, unpack_workspace


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pack and safely unpack symlink-free workspace archives for external test offload."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pack = sub.add_parser("pack", help="Pack a repository working tree into a symlink-free .tar.gz archive.")
    p_pack.add_argument("--repo", required=True, help="Path to target repository working tree.")
    p_pack.add_argument("--out", required=True, help="Output .tar.gz file path.")
    p_pack.add_argument(
        "--include-skill-root",
        default=None,
        help="Optional auto-refine skill/core root whose scripts/ and probes/ are bundled under .auto-refine-runtime/.",
    )

    p_unpack = sub.add_parser("unpack", help="Safely validate and unpack a staged .tar.gz archive.")
    p_unpack.add_argument("--archive", required=True, help="Input .tar.gz archive path.")
    p_unpack.add_argument("--dest", required=True, help="Destination directory on target host.")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "pack":
            res = pack_workspace(
                repo_dir=args.repo,
                out_archive=args.out,
                include_skill_root=args.include_skill_root,
            )
            print(json.dumps(res, indent=2))
            return 0
        if args.cmd == "unpack":
            res = unpack_workspace(archive_path=args.archive, dest_dir=args.dest)
            print(json.dumps(res, indent=2))
            return 0
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"[stage-workspace] error: {exc}", file=sys.stderr)
        return 2
    return 2
