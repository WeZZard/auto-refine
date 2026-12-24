"""File helpers that always close their handles, so tests emit no ResourceWarning."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from typing import Any


def make_temp_dir(case: unittest.TestCase) -> str:
    """Allocate a temporary directory cleaned up automatically when `case` finishes (Python 3.9+)."""
    temp_dir = tempfile.TemporaryDirectory()
    case.addCleanup(temp_dir.cleanup)
    return temp_dir.name


def _ensure_parent(path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)


def read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def write_text(path: str, content: str) -> str:
    _ensure_parent(path)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def write_bytes(path: str, content: bytes) -> str:
    _ensure_parent(path)
    with open(path, "wb") as fh:
        fh.write(content)
    return path


def read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: str, payload: Any) -> str:
    return write_text(path, json.dumps(payload, indent=2) + "\n")


def write_jsonl(path: str, records: list[dict[str, Any]]) -> str:
    return write_text(path, "".join(json.dumps(record) + "\n" for record in records))


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
