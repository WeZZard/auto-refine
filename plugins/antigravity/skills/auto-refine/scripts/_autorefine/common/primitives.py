"""Shared file I/O, path bounds, time, hashing, image validation, and session slugs (Layer 0)."""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
from contextlib import contextmanager
from typing import Any, Iterator
from zoneinfo import ZoneInfo

# --- common/io.py ---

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


# --- common/fs_bounds.py ---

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


# --- common/time_utils.py ---

def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_clock_or_iso(spec: str, tz: ZoneInfo, now: dt.datetime) -> dt.datetime:
    """Parse an HH:MM clock string or ISO-8601 datetime into a timezone-aware datetime."""
    raw = spec.strip()
    if len(raw) in (4, 5) and ":" in raw and "T" not in raw and "-" not in raw:
        hour_s, min_s = raw.split(":", 1)
        hour, minute = int(hour_s), int(min_s)
        local_now = now.astimezone(tz)
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local_now:
            candidate += dt.timedelta(days=1)
        return candidate

    normalized = raw.replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def resolve_now(now_override: str | None, tz: ZoneInfo) -> dt.datetime:
    """Resolve current time in `tz`, honoring an optional test override."""
    if now_override:
        return parse_clock_or_iso(now_override, tz, dt.datetime.now(tz))
    return dt.datetime.now(tz)


# --- common/hashing.py ---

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


# --- common/images.py ---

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


# --- common/slugs.py ---

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def slugify(raw: str, fallback: str = "item") -> str:
    """Convert arbitrary text into a lowercase ASCII hyphenated slug."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-")
    return cleaned or fallback


def validate_slug(raw: str | None, field_name: str) -> str:
    """Validate lowercase slug identifiers (`^[a-z0-9][a-z0-9_-]*$`)."""
    val = str(raw or "").strip()
    if not val or not SLUG_RE.match(val):
        raise ValueError(f"Invalid {field_name} '{raw}': must match ^[a-z0-9][a-z0-9_-]*$")
    return val


def slug_variants(raw: str | None) -> list[str]:
    """Return ordered `[exact, hyphenated, underscored]` lookup variants for `raw`."""
    if not raw:
        return []
    val = str(raw).strip()
    hyph = slugify(val, "")
    under = hyph.replace("-", "_")
    out: list[str] = []
    for item in (val, hyph, under):
        if item and item not in out:
            out.append(item)
    return out


def format_session_timestamp(now: dt.datetime) -> str:
    """Format a timezone-aware datetime as `<YYYYMMDD>T<HHMMSS><Z|+HHMM|-HHMM>`."""
    offset = now.utcoffset()
    if offset is None or offset.total_seconds() == 0:
        tz_suffix = "Z"
    else:
        total_min = int(round(offset.total_seconds() / 60.0))
        sign = "+" if total_min >= 0 else "-"
        abs_min = abs(total_min)
        tz_suffix = f"{sign}{abs_min // 60:02d}{abs_min % 60:02d}"
    return now.strftime("%Y%m%dT%H%M%S") + tz_suffix


def format_session_id(
    task: str,
    product: str,
    platform: str,
    tz_name: str = "UTC",
    now: dt.datetime | None = None,
) -> str:
    """Format `<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>`."""
    t_slug = slugify(task, "task")
    p_slug = slugify(product, "product")
    plat_slug = slugify(platform, "platform")

    base_dt = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if base_dt.tzinfo is None:
        base_dt = base_dt.replace(tzinfo=dt.timezone.utc)

    tz_clean = tz_name.strip()
    if tz_clean.upper() in ("UTC", "Z", "ETC/UTC"):
        localized = base_dt.astimezone(dt.timezone.utc)
        stamp = localized.strftime("%Y%m%dT%H%M%SZ")
    else:
        localized = base_dt.astimezone(ZoneInfo(tz_clean))
        stamp = localized.strftime("%Y%m%dT%H%M%S%z")

    return f"{t_slug}-{p_slug}-{plat_slug}-{stamp}"


def allocate_next_run_dir(session_dir: str) -> tuple[int, str]:
    """Create and return `(run_index, run_dir)` for `run-1`, `run-2`, ... inside `session_dir`."""
    os.makedirs(session_dir, exist_ok=True)
    run_re = re.compile(r"^run-([1-9][0-9]*)$")

    while True:
        existing: list[int] = []
        for entry in os.listdir(session_dir):
            m = run_re.match(entry)
            if m and os.path.isdir(os.path.join(session_dir, entry)):
                existing.append(int(m.group(1)))
        next_idx = max(existing, default=0) + 1
        candidate = os.path.join(session_dir, f"run-{next_idx}")
        try:
            os.makedirs(candidate, exist_ok=False)
            os.makedirs(os.path.join(candidate, "cases"), exist_ok=True)
            return (next_idx, os.path.abspath(candidate))
        except FileExistsError:
            continue


AUTO_REFINE_GITIGNORE_CONTENT = "*\n!.gitignore\n!baselines/\n!baselines/*.json\n"


def ensure_auto_refine_gitignore(path: str) -> str | None:
    """Create or upgrade `<auto_refine_root>/.gitignore` so ephemeral runs are ignored while `baselines/*.json` are tracked."""
    cur = os.path.abspath(path)
    auto_refine_root: str | None = None
    while True:
        if os.path.basename(cur) == ".auto-refine":
            auto_refine_root = cur
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent

    os.makedirs(auto_refine_root, exist_ok=True)
    gitignore_path = os.path.join(auto_refine_root, ".gitignore")
    if os.path.lexists(gitignore_path):
        try:
            with open(gitignore_path, "r", encoding="utf-8") as fh:
                existing = fh.read()
        except OSError:
            return gitignore_path
        if existing.strip() == "*":
            with open(gitignore_path, "w", encoding="utf-8") as fh:
                fh.write(AUTO_REFINE_GITIGNORE_CONTENT)
        return gitignore_path
    try:
        with open(gitignore_path, "x", encoding="utf-8") as fh:
            fh.write(AUTO_REFINE_GITIGNORE_CONTENT)
    except FileExistsError:
        pass
    return gitignore_path


def allocate_session_and_run(
    runs_root: str,
    task: str = "playtest",
    product: str = "app",
    platform: str = "ios",
    tz_name: str = "UTC",
    session_id: str | None = None,
    session_dir: str | None = None,
    device: str = "",
) -> dict[str, Any]:
    """Initialize a session directory (if needed) and allocate its next `run-N` directory."""
    if session_dir:
        resolved_session = os.path.abspath(session_dir)
        resolved_id = os.path.basename(resolved_session)
    elif session_id:
        resolved_id = session_id
        resolved_session = os.path.abspath(os.path.join(runs_root, resolved_id))
    else:
        resolved_id = format_session_id(task=task, product=product, platform=platform, tz_name=tz_name)
        resolved_session = os.path.abspath(os.path.join(runs_root, resolved_id))

    ensure_auto_refine_gitignore(resolved_session)
    run_index, run_dir = allocate_next_run_dir(resolved_session)
    manifest_path = os.path.join(run_dir, "run_manifest.json")
    manifest: dict[str, Any] = {
        "session_id": resolved_id,
        "session_dir": resolved_session,
        "run_index": run_index,
        "run_dir": run_dir,
        "task": task,
        "product": product,
        "platform": platform,
        "device": device,
        "created_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cases": [],
    }
    save_json(manifest_path, manifest)
    return manifest
