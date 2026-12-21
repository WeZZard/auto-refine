"""Filesystem containment, symlink escape guards, and hardlink-or-copy helpers."""

from __future__ import annotations

import os
import shutil


def assert_within_real_root(real_root: str, candidate_path: str) -> str:
    """Verify `candidate_path` resolves inside `real_root` after following all symlinks."""
    real_cand = os.path.realpath(candidate_path)
    try:
        common = os.path.commonpath([real_root, real_cand])
    except ValueError as exc:
        raise ValueError(f"Refusing path outside root: {candidate_path}") from exc
    if common != real_root:
        raise ValueError(
            f"Refusing path '{candidate_path}' whose real path '{real_cand}' escapes root '{real_root}'."
        )
    return real_cand


def nearest_existing_dir(path: str | None) -> str:
    """Return `path` (if an existing directory) or its closest existing ancestor directory."""
    cur = os.path.abspath(path or os.getcwd())
    while not os.path.isdir(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            return os.getcwd()
        cur = parent
    return cur


def link_or_copy_file(src: str, dst: str) -> None:
    """Create a hardlink from `src` to `dst`, falling back to `shutil.copy2` across filesystems."""
    parent = os.path.dirname(os.path.abspath(dst))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.lexists(dst):
        os.unlink(dst)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)
