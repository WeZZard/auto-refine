"""Symlink-safe workspace source packer and safe unpacker for external test offload (Layer 1)."""

from __future__ import annotations

import contextlib
import os
import posixpath
import shutil
import stat
import tarfile
from typing import Any

from _autorefine.common import assert_within_real_root

EXCLUDED_DIRS = frozenset({".git", ".auto-refine", ".auto-refine-runtime", "DerivedData", ".build", "__pycache__"})
EXCLUDED_FILES = frozenset({".DS_Store"})
_SKILL_SUBDIRS = ("scripts", "probes")
_SKILL_EXCLUDED_DIRS = frozenset({"__pycache__", ".git"})


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _add_regular_file(tf: tarfile.TarFile, real_src: str, arcname: str) -> None:
    st = os.stat(real_src)
    info = tarfile.TarInfo(name=arcname)
    info.type = tarfile.REGTYPE
    info.size = st.st_size
    info.mode = stat.S_IMODE(st.st_mode)
    info.mtime = int(st.st_mtime)
    with open(real_src, "rb") as fh:
        tf.addfile(info, fh)


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class CaptureStager:
    """Packs and safely unpacks symlink-free `.tar.gz` workspace archives."""

    @classmethod
    def _resolve_entry(cls, full_path: str, rel_path: str, real_root: str) -> tuple[str, bool, bool]:
        if os.path.islink(full_path):
            real_target = os.path.realpath(full_path)
            try:
                assert_within_real_root(real_root, real_target)
            except ValueError as exc:
                raise ValueError(f"Symlink escapes root boundary: {rel_path} -> {real_target}") from exc
            if not os.path.exists(real_target):
                raise ValueError(f"Dangling symlink inside staged root: {rel_path}")
            is_dir, is_file = os.path.isdir(real_target), os.path.isfile(real_target)
            if not (is_dir or is_file):
                raise ValueError(f"Unsupported symlink target type: {rel_path}")
            return real_target, is_dir, is_file

        mode = os.lstat(full_path).st_mode
        is_dir, is_file = stat.S_ISDIR(mode), stat.S_ISREG(mode)
        target_path = os.path.realpath(full_path) if is_dir else full_path
        return target_path, is_dir, is_file

    @classmethod
    def _walk_and_pack_tree(
        cls, tf: tarfile.TarFile, root_dir: str, real_root: str, arc_prefix: str = "",
        *, excluded_dirs: frozenset[str] = EXCLUDED_DIRS, excluded_files: frozenset[str] = EXCLUDED_FILES,
    ) -> int:
        """Recursively pack regular files under `root_dir`, dereferencing safe intra-root symlinks."""
        file_count = 0

        def _visit(current_dir: str, rel_dir: str, seen_dirs: frozenset[str]) -> None:
            nonlocal file_count
            for name in sorted(os.listdir(current_dir)):
                if name in excluded_files:
                    continue
                full_path = os.path.join(current_dir, name)
                rel_path = f"{rel_dir}/{name}" if rel_dir else name
                arcname = f"{arc_prefix}/{rel_path}" if arc_prefix else rel_path
                target_path, is_dir, is_file = cls._resolve_entry(full_path, rel_path, real_root)

                if is_dir:
                    if name not in excluded_dirs and target_path not in seen_dirs:
                        _visit(target_path, rel_path, seen_dirs | {target_path})
                elif is_file:
                    _add_regular_file(tf, target_path, arcname)
                    file_count += 1

        _visit(root_dir, "", frozenset({real_root}))
        return file_count

    @classmethod
    def validate_tar_member(cls, member: tarfile.TarInfo) -> str:
        """Validate that a tar member is a safe relative file or directory path."""
        raw_name = member.name
        if not raw_name or raw_name.startswith(("/", "\\")):
            raise ValueError(f"Unsafe absolute archive member path: {raw_name!r}")
        if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
            raise ValueError(f"Unsafe non-regular archive member type: {raw_name!r}")
        if not (member.isfile() or member.isdir()):
            raise ValueError(f"Unsupported archive member type: {raw_name!r}")

        norm = posixpath.normpath(raw_name.replace("\\", "/"))
        parts = [part for part in norm.split("/") if part not in ("", ".")]
        if any(part == ".." for part in parts) or norm.startswith("/") or norm == "..":
            raise ValueError(f"Unsafe path traversal in archive member: {raw_name!r}")
        return "/".join(parts)

    @classmethod
    def pack_workspace(
        cls, repo_dir: str, out_archive: str, include_skill_root: str | None = None
    ) -> dict[str, Any]:
        """Pack `repo_dir` into a symlink-free `.tar.gz` archive at `out_archive`."""
        repo_abs = os.path.abspath(os.path.expanduser(repo_dir))
        if not os.path.isdir(repo_abs):
            raise FileNotFoundError(f"Repository directory does not exist: {repo_abs}")

        out_abs = os.path.abspath(os.path.expanduser(out_archive))
        os.makedirs(os.path.dirname(out_abs), exist_ok=True)
        tmp_out = f"{out_abs}.{os.getpid()}.tmp"
        file_count = 0
        included_skill_runtime = False

        try:
            with tarfile.open(tmp_out, mode="w:gz") as tf:
                file_count += cls._walk_and_pack_tree(tf, repo_abs, os.path.realpath(repo_abs))
                if include_skill_root:
                    skill_abs = os.path.abspath(os.path.expanduser(include_skill_root))
                    if not os.path.isdir(skill_abs):
                        raise FileNotFoundError(f"Skill root directory does not exist: {skill_abs}")
                    real_skill = os.path.realpath(skill_abs)
                    for sub_name in _SKILL_SUBDIRS:
                        sub_path = os.path.join(skill_abs, sub_name)
                        if not os.path.isdir(sub_path):
                            continue
                        file_count += cls._walk_and_pack_tree(
                            tf, sub_path, real_skill,
                            arc_prefix=f".auto-refine-runtime/{sub_name}",
                            excluded_dirs=_SKILL_EXCLUDED_DIRS,
                        )
                        included_skill_runtime = True
            os.replace(tmp_out, out_abs)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(tmp_out)
            raise

        return {
            "archive_path": out_abs, "file_count": file_count,
            "size_bytes": os.path.getsize(out_abs), "included_skill_runtime": included_skill_runtime,
        }

    @classmethod
    def unpack_workspace(cls, archive_path: str, dest_dir: str) -> dict[str, Any]:
        """Validate every member and safely unpack `archive_path` into `dest_dir`."""
        arch_abs = os.path.abspath(os.path.expanduser(archive_path))
        if not os.path.isfile(arch_abs):
            raise FileNotFoundError(f"Archive does not exist: {arch_abs}")

        dest_abs = os.path.abspath(os.path.expanduser(dest_dir))
        os.makedirs(dest_abs, exist_ok=True)
        real_dest = os.path.realpath(dest_abs)
        extracted_count = 0

        with tarfile.open(arch_abs, mode="r:*") as tf:
            validated: list[tuple[tarfile.TarInfo, str]] = []
            for member in tf.getmembers():
                rel_safe = cls.validate_tar_member(member)
                if not rel_safe:
                    continue
                target_path = os.path.abspath(os.path.join(real_dest, rel_safe))
                assert_within_real_root(real_dest, target_path)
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
                    shutil.copyfileobj(src_fh, out_fh)
                mode = stat.S_IMODE(member.mode)
                if mode:
                    os.chmod(target_path, mode)
                extracted_count += 1

        return {"dest_dir": dest_abs, "extracted_count": extracted_count}


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

pack_workspace = CaptureStager.pack_workspace
unpack_workspace = CaptureStager.unpack_workspace
