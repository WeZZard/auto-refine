"""Real PNG (pure Python stdlib) and MP4 (ffmpeg) fixtures for tests."""

from __future__ import annotations

import os
import struct
import subprocess
import zlib

_NAMED_RGB: dict[str, tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "green": (0, 128, 0),
    "blue": (0, 0, 255),
}


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def make_png(path: str, color: str = "green", size: str = "160x120") -> str:
    """Write a valid RGB PNG fixture using only Python's standard library."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    w_str, h_str = size.lower().split("x", 1)
    width, height = int(w_str), int(h_str)
    rgb = _NAMED_RGB.get(color.lower())
    if rgb is None:
        raise ValueError(f"Unsupported PNG fixture color '{color}'; expected one of {sorted(_NAMED_RGB)}")

    pixel = bytes(rgb)
    row = b"\x00" + (pixel * width)
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(raw, level=6))
        + _png_chunk(b"IEND", b"")
    )
    with open(path, "wb") as fh:
        fh.write(png_bytes)
    return path


def make_mp4(path: str, filter_spec: str) -> str:
    """Render an MP4 from an ffmpeg lavfi filter, for example `color=c=red:s=160x120:r=30:d=0.4`."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", filter_spec, "-pix_fmt", "yuv420p", path],
        check=True,
    )
    return path


def make_solid_mp4(path: str, color: str, size: str = "160x120", fps: int = 30, seconds: float = 0.4) -> str:
    return make_mp4(path, f"color=c={color}:s={size}:r={fps}:d={seconds}")
