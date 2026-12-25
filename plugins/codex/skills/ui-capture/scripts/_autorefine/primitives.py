"""Shared file I/O, path bounds, time, hashing, image validation, and session slugs (Layer 0)."""

from __future__ import annotations

import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from typing import Any, Iterator
from zoneinfo import ZoneInfo

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_RUN_DIR_RE = re.compile(r"^run-([1-9][0-9]*)$")
_AUTO_REFINE_GITIGNORE = "*\n!.gitignore\n!baselines/\n!baselines/*.json\n"


def _ensure_parent_dir(path: str) -> str:
    abs_path = os.path.abspath(path)
    if parent := os.path.dirname(abs_path):
        os.makedirs(parent, exist_ok=True)
    return abs_path


def load_json(path: str) -> dict[str, Any]:
    """Read a UTF-8 JSON object from disk."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


_UNSUPPORTED_FSYNC_ERRNOS = frozenset(
    code for code in (
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOSYS", None),
    )
    if isinstance(code, int)
)


def fsync_dir(dir_path: str) -> None:
    """Flush directory metadata to stable storage, ignoring only unsupported-fsync filesystem errnos."""
    try:
        fd = os.open(dir_path, os.O_RDONLY)
    except OSError as exc:
        if exc.errno in (getattr(errno, "EINVAL", 22), getattr(errno, "EISDIR", 21)):
            return
        raise
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_FSYNC_ERRNOS:
            raise
    finally:
        os.close(fd)


def atomic_write_bytes(path: str, data: bytes) -> str:
    """Durably and atomically write raw bytes using a unique sibling temporary file, `fsync`, and `os.replace`."""
    abs_path = _ensure_parent_dir(path)
    parent = os.path.dirname(abs_path)
    base = os.path.basename(abs_path)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=parent, prefix=f".{base}.", suffix=".tmp", delete=False
        ) as fh:
            tmp_path = fh.name
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
        fsync_dir(parent)
        return abs_path
    except BaseException:
        if tmp_path and os.path.lexists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_text(path: str, content: str) -> str:
    """Atomically write UTF-8 text using a unique sibling temporary file and `os.replace`."""
    return atomic_write_bytes(path, content.encode("utf-8"))


def save_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically persist a UTF-8 JSON object using a unique sibling temp file."""
    serialized = json.dumps(payload, indent=2) + "\n"
    atomic_write_text(path, serialized)


_FILE_LOCK_REGISTRY_GUARD = threading.Lock()
_FILE_LOCK_REGISTRY: dict[str, threading.RLock] = {}
_FILE_LOCK_THREAD_STATE = threading.local()
_ACTIVE_LOCK_FDS: set[int] = set()


def _acquire_file_lock_fork_guard() -> None:
    _FILE_LOCK_REGISTRY_GUARD.acquire()


def _release_file_lock_fork_guard() -> None:
    _FILE_LOCK_REGISTRY_GUARD.release()


def _reset_file_lock_state_after_fork() -> None:
    global _FILE_LOCK_REGISTRY_GUARD, _FILE_LOCK_REGISTRY, _FILE_LOCK_THREAD_STATE, _ACTIVE_LOCK_FDS
    inherited_fds = list(_ACTIVE_LOCK_FDS)
    _ACTIVE_LOCK_FDS = set()
    # Close inherited lock descriptors in the child WITHOUT calling LOCK_UN so the parent's flock stays held.
    for fd in inherited_fds:
        try:
            os.close(fd)
        except OSError:
            pass
    _FILE_LOCK_REGISTRY_GUARD = threading.Lock()
    _FILE_LOCK_REGISTRY = {}
    _FILE_LOCK_THREAD_STATE = threading.local()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_acquire_file_lock_fork_guard,
        after_in_parent=_release_file_lock_fork_guard,
        after_in_child=_reset_file_lock_state_after_fork,
    )


@contextmanager
def locked_file(target_path: str) -> Iterator[None]:
    """Serialize concurrent read-modify-write operations on `target_path` across threads and processes (re-entrant per thread, fork-safe)."""
    lock_path = f"{_ensure_parent_dir(target_path)}.lock"
    lock_key = os.path.realpath(lock_path)
    with _FILE_LOCK_REGISTRY_GUARD:
        thread_lock = _FILE_LOCK_REGISTRY.get(lock_key)
        if thread_lock is None:
            thread_lock = threading.RLock()
            _FILE_LOCK_REGISTRY[lock_key] = thread_lock

    depths: dict[str, int] | None = getattr(_FILE_LOCK_THREAD_STATE, "depths", None)
    if depths is None:
        depths = {}
        _FILE_LOCK_THREAD_STATE.depths = depths

    owner_pid = os.getpid()
    thread_lock.acquire()
    try:
        depth = depths.get(lock_key, 0)
        if depth > 0:
            depths[lock_key] = depth + 1
            try:
                yield
            finally:
                if os.getpid() == owner_pid:
                    depths[lock_key] = depth
            return

        fd = -1
        locked = False
        try:
            with _FILE_LOCK_REGISTRY_GUARD:
                fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
                _ACTIVE_LOCK_FDS.add(fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
            depths[lock_key] = 1
            yield
        finally:
            if os.getpid() == owner_pid:
                if locked:
                    depths.pop(lock_key, None)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                if fd >= 0:
                    fd_to_close = fd
                    fd = -1
                    with _FILE_LOCK_REGISTRY_GUARD:
                        _ACTIVE_LOCK_FDS.discard(fd_to_close)
                        os.close(fd_to_close)
    finally:
        if os.getpid() == owner_pid:
            thread_lock.release()


@contextmanager
def locked_files(*target_paths: str) -> Iterator[None]:
    """Acquire multiple `locked_file` locks in one deterministic global canonical order to prevent AB-BA deadlocks."""
    by_key: dict[str, str] = {}
    for raw in target_paths:
        if not raw:
            continue
        lock_key = os.path.realpath(f"{_ensure_parent_dir(raw)}.lock")
        by_key.setdefault(lock_key, raw)
    with ExitStack() as stack:
        for key in sorted(by_key):
            stack.enter_context(locked_file(by_key[key]))
        yield


@contextmanager
def session_admission_lock(session_dir: str) -> Iterator[None]:
    """Serialize session directory reservation, bootstrap marker admission, and rollback without polluting `runs_root`."""
    abs_dir = os.path.abspath(session_dir)
    parent = os.path.dirname(abs_dir)
    canonical_parent = os.path.realpath(parent) if os.path.exists(parent) else parent
    canonical_target = os.path.join(canonical_parent, os.path.basename(abs_dir))
    lock_root = os.path.join(tempfile.gettempdir(), "autorefine-session-locks")
    os.makedirs(lock_root, exist_ok=True)
    lock_target = os.path.join(lock_root, sha256_text(canonical_target)[:32])
    with locked_file(lock_target):
        yield


def assert_within_real_root(real_root: str, candidate_path: str) -> str:
    """Verify `candidate_path` resolves inside `real_root` after following all symlinks."""
    real_cand = os.path.realpath(candidate_path)
    try:
        common = os.path.commonpath([real_root, real_cand])
    except ValueError as exc:
        raise ValueError(f"Refusing path outside root: {candidate_path}") from exc
    if common != real_root:
        raise ValueError(f"Refusing path '{candidate_path}' whose real path '{real_cand}' escapes root '{real_root}'.")
    return real_cand


def nearest_existing_dir(path: str | None) -> str:
    """Return `path` (if an existing directory) or its closest existing ancestor directory."""
    cur = os.path.abspath(path or os.getcwd())
    while not os.path.isdir(cur):
        if (parent := os.path.dirname(cur)) == cur:
            return os.getcwd()
        cur = parent
    return cur


def link_or_copy_file(src: str, dst: str) -> None:
    """Create a hardlink from `src` to `dst`, falling back to `shutil.copy2` across filesystems."""
    _ensure_parent_dir(dst)
    if os.path.lexists(dst):
        os.unlink(dst)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_clock_or_iso(spec: str, tz: ZoneInfo, now: dt.datetime) -> dt.datetime:
    """Parse an HH:MM clock string or ISO-8601 datetime into a timezone-aware datetime."""
    raw = spec.strip()
    if len(raw) in (4, 5) and ":" in raw and "T" not in raw and "-" not in raw:
        hour, minute = (int(p) for p in raw.split(":", 1))
        local_now = now.astimezone(tz)
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return candidate + dt.timedelta(days=1) if candidate <= local_now else candidate
    parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed.astimezone(tz)


def resolve_now(now_override: str | None, tz: ZoneInfo) -> dt.datetime:
    """Resolve current time in `tz`, honoring an optional test override."""
    now = dt.datetime.now(tz)
    return parse_clock_or_iso(now_override, tz, now) if now_override else now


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
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def compute_tree_manifest(
    root_path: str, *, include_build_dirs: bool = True, exclude_standard: bool = True
) -> dict[str, Any]:
    """Compute deterministic per-file and aggregate SHA-256 manifest for a file or directory."""
    abs_root = os.path.abspath(root_path)
    if os.path.isfile(abs_root):
        digest, rel = sha256_file(abs_root), os.path.basename(abs_root)
        return {"entry_file": rel, "file_count": 1, "files": [{"path": rel, "sha256": digest, "bytes": os.path.getsize(abs_root)}], "sha256": digest}
    if not os.path.isdir(abs_root):
        raise FileNotFoundError(f"Path does not exist: {abs_root}")

    if exclude_standard:
        excluded = {".git", ".auto-refine", "node_modules", "__pycache__"} | (set() if include_build_dirs else {".build", "DerivedData"})
    else:
        excluded = set()
    entries, agg = [], hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(abs_root):
        dirnames[:] = sorted(d for d in dirnames if d not in excluded)
        for fn in sorted(filenames):
            if exclude_standard and (fn == ".DS_Store" or fn.endswith(".pyc")):
                continue
            full = os.path.join(dirpath, fn)
            if os.path.islink(full) and not os.path.exists(full):
                continue
            rel = os.path.relpath(full, abs_root).replace(os.sep, "/")
            f_hash = sha256_file(full)
            entries.append({"path": rel, "sha256": f_hash, "bytes": os.path.getsize(full)})
            agg.update(f"{rel}\0{f_hash}\n".encode("utf-8"))
    return {"entry_file": None, "file_count": len(entries), "files": entries, "sha256": agg.hexdigest()}


def is_real_image_file(path: str) -> bool:
    """Verify `path` has a supported raster image extension and valid magic header bytes."""
    if os.path.splitext(path)[1].lower() not in IMAGE_EXTENSIONS or not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    return head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")) or (
        len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    )


def validate_image_reference(raw_ref: str, *, anchor_dir: str | None = None, field_name: str = "source_frame") -> str:
    """Validate that a frame reference has an image extension and, when on disk, real image magic bytes."""
    if not (cleaned := (raw_ref or "").strip()):
        raise ValueError(f"{field_name} must be non-empty.")
    if os.path.splitext(cleaned)[1].lower() not in IMAGE_EXTENSIONS:
        raise ValueError(f"{field_name} '{cleaned}' must be an image file ({sorted(IMAGE_EXTENSIONS)}).")
    candidates = [cleaned] if (not anchor_dir or os.path.isabs(cleaned)) else [os.path.join(anchor_dir, cleaned), cleaned]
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
            w, h = struct.unpack(">II", header[16:24])
            if w > 0 and h > 0:
                return (int(w), int(h))
    except OSError:
        pass
    if shutil.which("ffprobe"):
        try:
            cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", path]
            streams = json.loads(subprocess.check_output(cmd, text=True)).get("streams") or []
            if streams and (w := int(streams[0].get("width") or 0)) > 0 and (h := int(streams[0].get("height") or 0)) > 0:
                return (w, h)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return None


def slugify(raw: str, fallback: str = "item") -> str:
    """Convert arbitrary text into a lowercase ASCII hyphenated slug."""
    return re.sub(r"[^a-z0-9]+", "-", (raw or "").strip().lower()).strip("-") or fallback


def validate_slug(raw: str | None, field_name: str) -> str:
    """Validate lowercase slug identifiers (`^[a-z0-9][a-z0-9_-]*$`)."""
    val = str(raw or "").strip()
    if not val or not SLUG_RE.match(val):
        raise ValueError(f"Invalid {field_name} '{raw}': must match ^[a-z0-9][a-z0-9_-]*$")
    return val


def normalize_case_id(raw: Any) -> str:
    """Normalize a manifest or CLI case identifier, preserving numeric zero."""
    if raw is None or isinstance(raw, bool):
        return ""
    return str(raw).strip()


def slug_variants(raw: Any) -> list[str]:
    """Return ordered `[exact, hyphenated, underscored]` lookup variants for `raw`."""
    val = normalize_case_id(raw)
    if not val:
        return []
    hyph = slugify(val, "")
    return list(dict.fromkeys(x for x in (val, hyph, hyph.replace("-", "_")) if x))


def format_session_id(
    task: str, product: str, platform: str, tz_name: str = "UTC", *, now: dt.datetime | None = None
) -> str:
    base_dt = now.astimezone(dt.timezone.utc) if now is not None else dt.datetime.now(dt.timezone.utc)
    tz_clean = tz_name.strip()
    stamp = (
        base_dt.strftime("%Y%m%dT%H%M%SZ")
        if tz_clean.upper() in ("UTC", "Z", "ETC/UTC")
        else base_dt.astimezone(ZoneInfo(tz_clean)).strftime("%Y%m%dT%H%M%S%z")
    )
    return f"{slugify(task, 'task')}-{slugify(product, 'product')}-{slugify(platform, 'platform')}-{stamp}"


_format_session_id = format_session_id


def reserve_new_session_dir(
    runs_root: str, base_session_id: str, *, bootstrap_marker: bool = False
) -> tuple[str, str]:
    """Atomically reserve a brand-new exclusive session directory under `runs_root`."""
    root_abs = os.path.abspath(runs_root)
    os.makedirs(root_abs, exist_ok=True)
    suffix = 0
    while True:
        cand_id = base_session_id if suffix == 0 else f"{base_session_id}-{suffix + 1}"
        cand_dir = os.path.abspath(os.path.join(root_abs, cand_id))
        with session_admission_lock(cand_dir):
            try:
                os.makedirs(cand_dir, exist_ok=False)
            except FileExistsError:
                suffix += 1
                continue
            if bootstrap_marker:
                marker_path = os.path.join(cand_dir, BOOTSTRAP_MARKER_NAME)
                with open(marker_path, "w", encoding="utf-8") as fh:
                    fh.write(f"pid={os.getpid()}\n")
            return (cand_id, cand_dir)


def _allocate_next_run_dir(session_dir: str) -> tuple[int, str]:
    os.makedirs(session_dir, exist_ok=True)
    while True:
        existing = [int(m.group(1)) for e in os.listdir(session_dir) if (m := _RUN_DIR_RE.match(e)) and os.path.isdir(os.path.join(session_dir, e))]
        next_idx = max(existing, default=0) + 1
        candidate = os.path.join(session_dir, f"run-{next_idx}")
        try:
            os.makedirs(candidate, exist_ok=False)
            os.makedirs(os.path.join(candidate, "cases"), exist_ok=True)
            return (next_idx, os.path.abspath(candidate))
        except FileExistsError:
            continue


def ensure_auto_refine_gitignore(path: str) -> str | None:
    """Create or upgrade `<auto_refine_root>/.gitignore` so ephemeral runs are ignored while `baselines/*.json` are tracked."""
    cur = os.path.abspath(path)
    while os.path.basename(cur) != ".auto-refine":
        if (parent := os.path.dirname(cur)) == cur:
            return None
        cur = parent
    os.makedirs(cur, exist_ok=True)
    gitignore_path = os.path.join(cur, ".gitignore")
    if os.path.lexists(gitignore_path):
        try:
            with open(gitignore_path, "r", encoding="utf-8") as fh:
                existing = fh.read()
        except OSError:
            return gitignore_path
        if existing.strip() == "*":
            with open(gitignore_path, "w", encoding="utf-8") as fh:
                fh.write(_AUTO_REFINE_GITIGNORE)
        return gitignore_path
    try:
        with open(gitignore_path, "x", encoding="utf-8") as fh:
            fh.write(_AUTO_REFINE_GITIGNORE)
    except FileExistsError:
        pass
    return gitignore_path


BOOTSTRAP_MARKER_NAME = ".bootstrapping"


def allocate_session_and_run(
    runs_root: str, task: str = "playtest", product: str = "app", platform: str = "ios",
    tz_name: str = "UTC", session_id: str | None = None, session_dir: str | None = None, device: str = "",
    *, allow_bootstrapping: bool = False,
) -> dict[str, Any]:
    """Allocate the next `run-N` directory, reserving an exclusive new session directory unless explicitly joining one."""
    explicit_join = bool(session_dir or session_id)
    if session_dir:
        resolved_session = os.path.abspath(session_dir)
        resolved_id = os.path.basename(resolved_session)
    elif session_id:
        resolved_id = session_id
        resolved_session = os.path.abspath(os.path.join(runs_root, session_id))
    else:
        resolved_id, resolved_session = reserve_new_session_dir(
            runs_root, _format_session_id(task, product, platform, tz_name)
        )
    with session_admission_lock(resolved_session):
        if explicit_join and not allow_bootstrapping and os.path.exists(os.path.join(resolved_session, BOOTSTRAP_MARKER_NAME)):
            raise RuntimeError(
                f"Session directory '{resolved_session}' is still bootstrapping; "
                "wait for bootstrap to commit before joining it."
            )
        ensure_auto_refine_gitignore(resolved_session)
        run_index, run_dir = _allocate_next_run_dir(resolved_session)
        manifest: dict[str, Any] = {
            "session_id": resolved_id, "session_dir": resolved_session, "run_index": run_index, "run_dir": run_dir,
            "task": task, "product": product, "platform": platform, "device": device, "udid": device,
            "created_at_utc": utc_now_iso(), "cases": [],
        }
        save_json(os.path.join(run_dir, "run_manifest.json"), manifest)
        return manifest
