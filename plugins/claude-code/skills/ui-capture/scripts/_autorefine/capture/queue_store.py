"""FIFO work-queue storage, host identity, locking, liveness pruning, and item metadata."""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time
from typing import Any, Iterator
import uuid

TEST_QUEUE = "test"
DEFAULT_TIMEOUTS = {"test": 3600.0, "merge": 1800.0}
HEARTBEAT_INTERVAL_SEC = 2.0
HEARTBEAT_STALE_SEC = 30.0
POLL_INTERVAL_SEC = 0.5
RETENTION_SEC = 24 * 3600.0
TERM_GRACE_SEC = 10.0

TERMINAL_STATES = {"done", "timeout", "cancelled", "abandoned"}
EXIT_TIMEOUT = 124
EXIT_CANCELLED = 130
EXIT_ABANDONED = 69
EXIT_WAIT_TIMEOUT = 75
EXIT_USAGE = 2

ENV_ROOT = "AUTO_REFINE_QUEUE_ROOT"
ENV_SWITCH = "AUTO_REFINE_QUEUE"
ENV_ITEM = "AUTO_REFINE_QUEUE_ITEM"
ENV_ITEM_ID = "AUTO_REFINE_QUEUE_ITEM_ID"


class QueueError(Exception):
    """A usage or state error reported to the caller with exit code 2."""


def host_machine_id() -> str:
    """Return the canonical hardware host UUID on macOS or a stable fallback elsewhere."""
    if sys.platform == "darwin":
        try:
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            buf = (ctypes.c_ubyte * 16)()

            class _Timespec(ctypes.Structure):
                _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

            ts = _Timespec(1, 0)
            if libc.gethostuuid(buf, ctypes.byref(ts)) == 0:
                return str(uuid.UUID(bytes=bytes(buf))).upper()
        except Exception:
            pass
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            raw = Path(path).read_text(encoding="utf-8").strip()
            if raw:
                return raw.upper()
        except OSError:
            continue
    return platform.node().strip() or "local"


def queue_root() -> Path:
    override = os.environ.get(ENV_ROOT)
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "AutoRefine" / "queues"
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state_home) / "auto-refine" / "queues"


def merge_queue_name(repo: str, branch: str) -> str:
    """Name of the merge queue for one target repository and branch."""
    try:
        out = subprocess.check_output(
            ["git", "-C", repo, "rev-parse", "--git-common-dir"], text=True, stderr=subprocess.PIPE
        ).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise QueueError(f"--merge-target: {repo!r} is not a git repository ({exc})") from exc
    common = Path(out)
    if not common.is_absolute():
        common = Path(repo) / common
    branch = branch.strip()
    if not branch:
        raise QueueError("--merge-target: branch must not be empty")
    digest = hashlib.sha256(f"{os.path.realpath(common)}\0{branch}".encode("utf-8")).hexdigest()[:12]
    return f"merge-{digest}"


def queue_kind(name: str) -> str:
    return "merge" if name.startswith("merge-") else "test"


def queue_dir(name: str) -> Path:
    return queue_root() / name


def items_dir(name: str) -> Path:
    return queue_dir(name) / "items"


def parse_item_id(item_id: str) -> tuple[str, int]:
    name, sep, seq = item_id.rpartition(".")
    if not sep or not name or not seq.isdigit():
        raise QueueError(f"invalid work item ID {item_id!r}; expected <queue>.<seq>")
    return name, int(seq)


def item_paths(name: str, seq: int) -> dict[str, Path]:
    base = items_dir(name) / f"{seq:08d}"
    return {
        "json": base.with_suffix(".json"),
        "log": base.with_suffix(".log"),
        "hb": base.with_suffix(".hb"),
        "runner_log": base.with_suffix(".runner.log"),
    }


@contextlib.contextmanager
def queue_lock(name: str) -> Iterator[None]:
    """Short critical section for reading and changing a queue's items."""
    qdir = queue_dir(name)
    items_dir(name).mkdir(parents=True, exist_ok=True)
    with open(qdir / "queue.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def read_item(name: str, seq: int) -> dict[str, Any] | None:
    path = item_paths(name, seq)["json"]
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_items(name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idir = items_dir(name)
    if not idir.is_dir():
        return out
    for path in idir.glob("*.json"):
        if path.name.startswith("."):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                out.append(json.load(fh))
        except (OSError, ValueError):
            continue
    out.sort(key=lambda it: it.get("seq", 0))
    return out


def save_item(item: dict[str, Any]) -> None:
    write_json_atomic(item_paths(item["queue"], item["seq"])["json"], item)


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def heartbeat_stale(item: dict[str, Any], now: float | None = None) -> bool:
    """Return True when an active work item's heartbeat file has aged past `HEARTBEAT_STALE_SEC`."""
    if item.get("state") not in ("queued", "running"):
        return False
    ref_now = time.time() if now is None else now
    hb = item_paths(item["queue"], item["seq"])["hb"]
    try:
        last = hb.stat().st_mtime
    except OSError:
        last = None
    if item.get("runner_pid") is None or last is None:
        return (ref_now - float(item.get("submitted_at", ref_now))) >= HEARTBEAT_STALE_SEC
    return (not pid_alive(item["runner_pid"])) or ((ref_now - last) >= HEARTBEAT_STALE_SEC)


def runner_alive(item: dict[str, Any], now: float) -> bool:
    """Return True while the runner process is alive in the OS process table (or still starting up)."""
    rpid = item.get("runner_pid")
    if rpid is not None:
        return pid_alive(rpid)
    return (now - float(item.get("submitted_at", now))) < HEARTBEAT_STALE_SEC


def inspect_items(name: str) -> list[dict[str, Any]]:
    """Read queue items without mutating item states, unlinking files, or signaling processes."""
    return load_items(name)


def prune(name: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    now = time.time()
    kept: list[dict[str, Any]] = []
    for item in items:
        state = item.get("state")
        if state in ("queued", "running") and not runner_alive(item, now):
            if item.get("pgid"):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(int(item["pgid"]), signal.SIGKILL)
            item["state"] = "abandoned"
            item["finished_at"] = now
            save_item(item)
        if item.get("state") in TERMINAL_STATES and now - float(item.get("finished_at") or now) > RETENTION_SEC:
            for path in item_paths(name, item["seq"]).values():
                with contextlib.suppress(OSError):
                    path.unlink()
            continue
        kept.append(item)
    return kept


def positions(items: list[dict[str, Any]]) -> dict[int, int]:
    """0 for the running item, 1.. for queued items in submission order."""
    pos: dict[int, int] = {}
    n = 0
    for item in items:
        if item.get("state") == "running":
            pos[item["seq"]] = 0
    for item in items:
        if item.get("state") == "queued":
            n += 1
            pos[item["seq"]] = n
    return pos


def public_view(item: dict[str, Any], position: int | None = None) -> dict[str, Any]:
    view = {
        k: item.get(k)
        for k in (
            "id",
            "queue",
            "label",
            "state",
            "exit_code",
            "cwd",
            "command",
            "timeout_sec",
            "submitted_at",
            "started_at",
            "finished_at",
            "runner_pid",
            "submitter_pid",
            "log",
        )
    }
    view["heartbeat_stale"] = heartbeat_stale(item)
    if position is not None:
        view["position"] = position
    return view
