"""Real PNG and MP4 fixtures generated with ffmpeg."""

from __future__ import annotations

import os
import subprocess


def make_png(path: str, color: str = "green", size: str = "160x120") -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s={size}:d=0.1", "-frames:v", "1", path],
        check=True,
    )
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
