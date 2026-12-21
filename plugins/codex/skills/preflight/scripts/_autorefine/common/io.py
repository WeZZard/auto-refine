"""Atomic UTF-8 JSON persistence and exclusive file locking."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from typing import Any, Iterator


def load_json(path: str) -> dict[str, Any]:
    """Read a UTF-8 JSON object from disk."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def save_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically persist a UTF-8 JSON object to disk using a PID-scoped sibling temp file."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{abs_path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, abs_path)


@contextmanager
def locked_file(target_path: str) -> Iterator[None]:
    """Serialize concurrent read-modify-write operations on `target_path` via `fcntl.flock`."""
    lock_path = f"{os.path.abspath(target_path)}.lock"
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
