"""Raster image magic-byte verification and dimension probing."""

from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def is_real_image_file(path: str) -> bool:
    """Verify `path` has a supported raster image extension and valid magic header bytes."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in IMAGE_EXTENSIONS or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if head.startswith(b"\xff\xd8\xff"):
        return True
    if head.startswith((b"GIF87a", b"GIF89a")):
        return True
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return False


def validate_image_reference(
    raw_ref: str,
    *,
    anchor_dir: str | None = None,
    field_name: str = "source_frame",
) -> str:
    """Validate that a frame reference has an image extension and, when on disk, real image magic bytes."""
    cleaned = (raw_ref or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    ext = os.path.splitext(cleaned)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        raise ValueError(f"{field_name} '{cleaned}' must be an image file ({sorted(IMAGE_EXTENSIONS)}).")
    candidates = [cleaned]
    if anchor_dir:
        candidates.append(os.path.join(anchor_dir, cleaned))
    for cand in candidates:
        if os.path.exists(cand):
            if not is_real_image_file(cand):
                raise ValueError(f"{field_name} '{cleaned}' is not a valid raster image file.")
            return cleaned
    return cleaned


def probe_image_dimensions(path: str | None) -> tuple[int, int] | None:
    """Return `(width, height)` for a raster image via PNG IHDR header or `ffprobe`."""
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as fh:
            header = fh.read(24)
        if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n" and header[12:16] == b"IHDR":
            width, height = struct.unpack(">II", header[16:24])
            if width > 0 and height > 0:
                return (int(width), int(height))
    except OSError:
        pass

    if shutil.which("ffprobe"):
        try:
            out = subprocess.check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height",
                    "-of",
                    "json",
                    path,
                ],
                text=True,
            )
            streams = json.loads(out).get("streams") or []
            if streams:
                width = int(streams[0].get("width") or 0)
                height = int(streams[0].get("height") or 0)
                if width > 0 and height > 0:
                    return (width, height)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return None
