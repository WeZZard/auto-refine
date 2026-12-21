"""Deterministic SHA-256 hashing for bytes, text, files, and directory trees."""

from __future__ import annotations

import hashlib
import os
from typing import Any


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return hex SHA-256 of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str) -> str:
    """Return streaming hex SHA-256 of a file on disk."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def compute_tree_manifest(root_path: str, *, include_build_dirs: bool = True) -> dict[str, Any]:
    """Compute deterministic per-file and aggregate SHA-256 manifest for a file or directory."""
    abs_root = os.path.abspath(root_path)
    if os.path.isfile(abs_root):
        digest = sha256_file(abs_root)
        rel = os.path.basename(abs_root)
        return {
            "entry_file": rel,
            "file_count": 1,
            "files": [{"path": rel, "sha256": digest, "bytes": os.path.getsize(abs_root)}],
            "sha256": digest,
        }

    if not os.path.isdir(abs_root):
        raise FileNotFoundError(f"Path does not exist: {abs_root}")

    excluded_dirs = {".git", ".auto-refine", "node_modules", "__pycache__"}
    if not include_build_dirs:
        excluded_dirs.update({".build", "DerivedData"})

    entries: list[dict[str, Any]] = []
    agg = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames[:] = sorted(d for d in dirnames if d not in excluded_dirs)
        for fn in sorted(filenames):
            if fn == ".DS_Store" or fn.endswith(".pyc"):
                continue
            full = os.path.join(dirpath, fn)
            if os.path.islink(full) and not os.path.exists(full):
                continue
            rel = os.path.relpath(full, abs_root).replace(os.sep, "/")
            f_hash = sha256_file(full)
            f_size = os.path.getsize(full)
            entries.append({"path": rel, "sha256": f_hash, "bytes": f_size})
            agg.update(f"{rel}\0{f_hash}\n".encode("utf-8"))

    return {
        "entry_file": None,
        "file_count": len(entries),
        "files": entries,
        "sha256": agg.hexdigest(),
    }
