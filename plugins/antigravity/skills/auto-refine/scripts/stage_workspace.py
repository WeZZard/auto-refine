#!/usr/bin/env python3
"""
Symlink-safe workspace source packer and safe unpacker for external test offload (AR-16).

Creates a single regular `.tar.gz` archive of a repository working tree excluding
`.git/`, `.auto-refine/`, `.auto-refine-runtime/`, `DerivedData/`, `.build/`,
`__pycache__/`, and `.DS_Store`. Intra-repository symlinks are materialized as
regular files or directories inside the archive so remote staging transports
never encounter symlinks; symlinks escaping the repository root fail closed.

CLI:
  stage_workspace.py pack --repo DIR --out ARCHIVE.tar.gz [--include-skill-root DIR]
  stage_workspace.py unpack --archive ARCHIVE.tar.gz --dest DIR
"""

from __future__ import annotations

import argparse
import io
import json
import os
import posixpath
import stat
import sys
import tarfile
from typing import Any

EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".auto-refine",
        ".auto-refine-runtime",
        "DerivedData",
        ".build",
        "__pycache__",
    }
)
EXCLUDED_FILES = frozenset({".DS_Store"})


def _is_within(base_real: str, candidate_real: str) -> bool:
    try:
        return os.path.commonpath([base_real, candidate_real]) == base_real
    except ValueError:
        return False


def _add_regular_file(tf: tarfile.TarFile, real_src: str, arcname: str) -> None:
    st = os.stat(real_src)
    info = tarfile.TarInfo(name=arcname)
    info.type = tarfile.REGTYPE
    info.size = st.st_size
    info.mode = stat.S_IMODE(st.st_mode)
    info.mtime = int(st.st_mtime)
    with open(real_src, "rb") as fh:
        tf.addfile(info, fh)


def _walk_and_pack_tree(
    tf: tarfile.TarFile,
    root_dir: str,
    real_root: str,
    arc_prefix: str = "",
    *,
    excluded_dirs: frozenset[str] = EXCLUDED_DIRS,
    excluded_files: frozenset[str] = EXCLUDED_FILES,
) -> int:
    """Recursively pack regular files under `root_dir`, dereferencing safe intra-root symlinks."""
    file_count = 0

    def _visit(current_dir: str, rel_dir: str, active_real_dirs: frozenset[str]) -> None:
        nonlocal file_count
        entries = sorted(os.listdir(current_dir))
        for name in entries:
            if name in excluded_files:
                continue
            full_path = os.path.join(current_dir, name)
            rel_path = f"{rel_dir}/{name}" if rel_dir else name
            arcname = f"{arc_prefix}/{rel_path}" if arc_prefix else rel_path

            is_link = os.path.islink(full_path)
            if is_link:
                real_target = os.path.realpath(full_path)
                if not _is_within(real_root, real_target):
                    raise ValueError(f"Symlink escapes root boundary: {rel_path} -> {real_target}")
                if not os.path.exists(real_target):
                    raise ValueError(f"Dangling symlink inside staged root: {rel_path}")
                if os.path.isdir(real_target):
                    if name in excluded_dirs:
                        continue
                    if real_target in active_real_dirs:
                        continue
                    _visit(real_target, rel_path, active_real_dirs | {real_target})
                elif os.path.isfile(real_target):
                    _add_regular_file(tf, real_target, arcname)
                    file_count += 1
                else:
                    raise ValueError(f"Unsupported symlink target type: {rel_path}")
            else:
                lst = os.lstat(full_path)
                mode = lst.st_mode
                if stat.S_ISDIR(mode):
                    if name in excluded_dirs:
                        continue
                    real_dir = os.path.realpath(full_path)
                    if real_dir in active_real_dirs:
                        continue
                    _visit(full_path, rel_path, active_real_dirs | {real_dir})
                elif stat.S_ISREG(mode):
                    _add_regular_file(tf, full_path, arcname)
                    file_count += 1
                else:
                    # Skip sockets/FIFOs/devices cleanly without aborting source staging
                    continue

    _visit(root_dir, "", frozenset({real_root}))
    return file_count


def pack_workspace(
    repo_dir: str,
    out_archive: str,
    include_skill_root: str | None = None,
) -> dict[str, Any]:
    """Pack `repo_dir` into a symlink-free `.tar.gz` archive at `out_archive`."""
    repo_abs = os.path.abspath(os.path.expanduser(repo_dir))
    if not os.path.isdir(repo_abs):
        raise FileNotFoundError(f"Repository directory does not exist: {repo_abs}")
    real_repo = os.path.realpath(repo_abs)

    out_abs = os.path.abspath(os.path.expanduser(out_archive))
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    tmp_out = f"{out_abs}.{os.getpid()}.tmp"

    file_count = 0
    included_skill_runtime = False
    try:
        with tarfile.open(tmp_out, mode="w:gz") as tf:
            file_count += _walk_and_pack_tree(tf, repo_abs, real_repo)
            if include_skill_root:
                skill_abs = os.path.abspath(os.path.expanduser(include_skill_root))
                if not os.path.isdir(skill_abs):
                    raise FileNotFoundError(f"Skill root directory does not exist: {skill_abs}")
                real_skill = os.path.realpath(skill_abs)
                for sub_name in ("scripts", "probes"):
                    sub_path = os.path.join(skill_abs, sub_name)
                    if os.path.isdir(sub_path):
                        file_count += _walk_and_pack_tree(
                            tf,
                            sub_path,
                            real_skill,
                            arc_prefix=f".auto-refine-runtime/{sub_name}",
                            excluded_dirs=frozenset({"__pycache__", ".git"}),
                        )
                        included_skill_runtime = True
        os.replace(tmp_out, out_abs)
    except Exception:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except OSError:
                pass
        raise

    return {
        "archive_path": out_abs,
        "file_count": file_count,
        "size_bytes": os.path.getsize(out_abs),
        "included_skill_runtime": included_skill_runtime,
    }


def _validate_tar_member(member: tarfile.TarInfo) -> str:
    raw_name = member.name
    if not raw_name or raw_name.startswith(("/", "\\")):
        raise ValueError(f"Unsafe absolute archive member path: {raw_name!r}")
    if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
        raise ValueError(f"Unsafe non-regular archive member type: {raw_name!r}")
    if not (member.isfile() or member.isdir()):
        raise ValueError(f"Unsupported archive member type: {raw_name!r}")

    norm = posixpath.normpath(raw_name.replace("\\", "/"))
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts) or norm.startswith("/") or norm == "..":
        raise ValueError(f"Unsafe path traversal in archive member: {raw_name!r}")
    return "/".join(parts)


def unpack_workspace(archive_path: str, dest_dir: str) -> dict[str, Any]:
    """Validate every member and safely unpack `archive_path` into `dest_dir`."""
    arch_abs = os.path.abspath(os.path.expanduser(archive_path))
    if not os.path.isfile(arch_abs):
        raise FileNotFoundError(f"Archive does not exist: {arch_abs}")

    dest_abs = os.path.abspath(os.path.expanduser(dest_dir))
    os.makedirs(dest_abs, exist_ok=True)
    real_dest = os.path.realpath(dest_abs)

    extracted_count = 0
    with tarfile.open(arch_abs, mode="r:*") as tf:
        members = tf.getmembers()
        validated: list[tuple[tarfile.TarInfo, str]] = []
        for member in members:
            rel_safe = _validate_tar_member(member)
            if not rel_safe:
                continue
            target_path = os.path.abspath(os.path.join(real_dest, rel_safe))
            if not _is_within(real_dest, target_path):
                raise ValueError(f"Archive member escapes destination: {member.name!r}")
            validated.append((member, target_path))

        for member, target_path in validated:
            if member.isdir():
                os.makedirs(target_path, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target_path), exist_ok=True)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise ValueError(f"Unable to read regular file member: {member.name!r}")
            with src_fh, open(target_path, "wb") as out_fh:
                while True:
                    chunk = src_fh.read(65536)
                    if not chunk:
                        break
                    out_fh.write(chunk)
            mode = stat.S_IMODE(member.mode)
            if mode:
                os.chmod(target_path, mode)
            extracted_count += 1

    return {
        "dest_dir": dest_abs,
        "extracted_count": extracted_count,
    }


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


if __name__ == "__main__":
    sys.exit(main())
