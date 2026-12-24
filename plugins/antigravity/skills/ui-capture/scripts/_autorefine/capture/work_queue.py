"""Machine-local FIFO test queue and per-branch merge queue store and runner (Layer 1)."""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import platform
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

# --- capture/queue_store.py ---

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


# --- capture/queue_runner.py ---

def _resolve_runner_entrypoint() -> str:
    wq_cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "work_queue.py"))
    if os.path.isfile(wq_cli):
        return wq_cli
    return os.path.abspath(__file__)


def note_stderr(msg: str) -> None:
    print(f"[work-queue] {msg}", file=sys.stderr, flush=True)


def submit(
    name: str,
    command: list[str],
    cwd: str | None = None,
    timeout: float | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    if not command:
        raise QueueError("no command given; put it after `--`")
    if os.environ.get(ENV_ITEM) == name:
        raise QueueError(
            f"already running inside a {name!r} work item; use `run` to run nested work inline"
        )
    resolved_cwd = os.path.abspath(cwd or os.getcwd())
    if timeout is None:
        timeout = DEFAULT_TIMEOUTS[queue_kind(name)]
    runner_entry = _resolve_runner_entrypoint()
    with queue_lock(name):
        qdir = queue_dir(name)
        seq_path = qdir / "next_seq"
        try:
            seq = int(seq_path.read_text().strip() or "1")
        except (OSError, ValueError):
            seq = 1
        seq_path.write_text(f"{seq + 1}\n")
        paths = item_paths(name, seq)
        item = {
            "id": f"{name}.{seq}",
            "seq": seq,
            "queue": name,
            "label": label or os.path.basename(command[0]),
            "command": list(command),
            "cwd": resolved_cwd,
            "timeout_sec": float(timeout),
            "state": "queued",
            "exit_code": None,
            "submitted_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "submitter_pid": os.getpid(),
            "runner_pid": None,
            "log": str(paths["log"]),
        }
        save_item(item)
        paths["log"].touch()
        with open(paths["runner_log"], "ab") as rlog:
            proc = subprocess.Popen(
                [sys.executable, runner_entry, "_runner", name, str(seq)],
                stdin=subprocess.DEVNULL,
                stdout=rlog,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        item["runner_pid"] = proc.pid
        save_item(item)
        pos = positions(prune(name, load_items(name))).get(seq)
    return public_view(item, pos)


def _heartbeat(path: Path, stop: threading.Event) -> None:
    while not stop.is_set():
        with contextlib.suppress(OSError):
            path.touch()
        stop.wait(HEARTBEAT_INTERVAL_SEC)


def _terminate_group(proc: subprocess.Popen[Any]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=TERM_GRACE_SEC)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def run_item(name: str, seq: int) -> int:
    paths = item_paths(name, seq)
    stop = threading.Event()
    threading.Thread(target=_heartbeat, args=(paths["hb"], stop), daemon=True).start()
    cancelled = threading.Event()

    def on_term(_signum: int, _frame: Any) -> None:
        cancelled.set()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    try:
        while True:
            with queue_lock(name):
                items = prune(name, load_items(name))
                mine = next((it for it in items if it["seq"] == seq), None)
                if mine is None or mine.get("state") != "queued":
                    return 0
                if cancelled.is_set():
                    mine.update(state="cancelled", exit_code=EXIT_CANCELLED, finished_at=time.time())
                    save_item(mine)
                    return 0
                running = any(it.get("state") == "running" for it in items)
                head = next((it for it in items if it.get("state") == "queued"), None)
                if not running and head is not None and head["seq"] == seq:
                    mine.update(state="running", started_at=time.time(), runner_pid=os.getpid())
                    save_item(mine)
                    break
            time.sleep(POLL_INTERVAL_SEC)

        env = dict(os.environ)
        env[ENV_ITEM] = name
        env[ENV_ITEM_ID] = mine["id"]
        timeout = float(mine.get("timeout_sec") or 0)
        with open(paths["log"], "ab") as log:
            try:
                proc = subprocess.Popen(
                    mine["command"],
                    cwd=mine["cwd"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except OSError as exc:
                log.write(f"[work-queue] failed to start command: {exc}\n".encode("utf-8"))
                state, code = "done", 127
            else:
                with queue_lock(name):
                    current = read_item(name, seq) or mine
                    current["pgid"] = proc.pid
                    save_item(current)
                deadline = time.time() + timeout if timeout > 0 else None
                state, code = "done", None
                while code is None:
                    try:
                        code = proc.wait(timeout=POLL_INTERVAL_SEC)
                    except subprocess.TimeoutExpired:
                        if cancelled.is_set():
                            _terminate_group(proc)
                            state, code = "cancelled", EXIT_CANCELLED
                        elif deadline is not None and time.time() >= deadline:
                            log.write(
                                f"\n[work-queue] time limit of {timeout:g}s reached; terminating\n".encode("utf-8")
                            )
                            log.flush()
                            _terminate_group(proc)
                            state, code = "timeout", EXIT_TIMEOUT
        with queue_lock(name):
            item = read_item(name, seq) or mine
            item.update(state=state, exit_code=code, finished_at=time.time())
            save_item(item)
        return 0
    finally:
        stop.set()


def exit_code_for(item: dict[str, Any]) -> int:
    state = item.get("state")
    if state == "abandoned":
        return EXIT_ABANDONED
    if state == "cancelled":
        return EXIT_CANCELLED
    if state == "timeout":
        return EXIT_TIMEOUT
    code = item.get("exit_code")
    return int(code) if code is not None else 1


def wait(item_id: str, timeout: float | None = None, stream_log: bool = True) -> int:
    name, seq = parse_item_id(item_id)
    paths = item_paths(name, seq)
    if read_item(name, seq) is None:
        raise QueueError(f"unknown work item {item_id!r}")
    deadline = time.time() + timeout if timeout else None
    offset = 0
    last_note = None
    out = sys.stdout.buffer

    def drain() -> None:
        nonlocal offset
        if not stream_log:
            return
        try:
            with open(paths["log"], "rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError:
            return
        if chunk:
            out.write(chunk)
            out.flush()
            offset += len(chunk)

    while True:
        with queue_lock(name):
            items = prune(name, load_items(name))
        item = next((it for it in items if it["seq"] == seq), None) or read_item(name, seq)
        if item is None:
            raise QueueError(f"work item {item_id!r} disappeared")
        state = item.get("state")
        if state == "queued":
            note = f"{item_id} queued at position {positions(items).get(seq)}"
        elif state == "running":
            note = f"{item_id} running"
        else:
            note = None
        if note and note != last_note:
            note_stderr(note)
            last_note = note
        drain()
        if state in TERMINAL_STATES:
            drain()
            code = exit_code_for(item)
            note_stderr(f"{item_id} {state} exit={code}")
            return code
        if deadline is not None and time.time() >= deadline:
            note_stderr(f"{item_id} still {state}; wait limit reached, the item continues")
            return EXIT_WAIT_TIMEOUT
        time.sleep(POLL_INTERVAL_SEC)


def run(
    name: str,
    command: list[str],
    cwd: str | None = None,
    timeout: float | None = None,
    label: str | None = None,
) -> int:
    if os.environ.get(ENV_ITEM) == name:
        if not command:
            raise QueueError("no command given; put it after `--`")
        return subprocess.call(command, cwd=cwd or None)
    view = submit(name, command, cwd=cwd, timeout=timeout, label=label)
    note_stderr(f"submitted {view['id']} (log: {view['log']})")
    return wait(view["id"])


def status(name: str | None, item_id: str | None, all_queues: bool) -> dict[str, Any]:
    """Return a pure read-only snapshot of queue items without reaping or mutating disk state."""
    if item_id:
        qname, seq = parse_item_id(item_id)
        items = inspect_items(qname)
        item = next((it for it in items if it["seq"] == seq), None)
        if item is None:
            raise QueueError(f"unknown work item {item_id!r}")
        return public_view(item, positions(items).get(seq))
    root = queue_root()
    names = (
        sorted(p.name for p in root.iterdir() if p.is_dir())
        if all_queues and root.is_dir()
        else [name or TEST_QUEUE]
    )
    queues = []
    for qname in names:
        items = inspect_items(qname)
        pos = positions(items)
        meta_path = queue_dir(qname) / "meta.json"
        meta = {}
        with contextlib.suppress(OSError, ValueError):
            meta = json.loads(meta_path.read_text())
        queues.append(
            {
                "queue": qname,
                "target": meta or None,
                "items": [public_view(it, pos.get(it["seq"])) for it in items],
            }
        )
    return {"root": str(root), "queues": queues}


def prune_queues(name: str | None, all_queues: bool) -> dict[str, Any]:
    """Explicitly reap dead runners and purge expired terminal work-queue items."""
    root = queue_root()
    names = (
        sorted(p.name for p in root.iterdir() if p.is_dir())
        if all_queues and root.is_dir()
        else [name or TEST_QUEUE]
    )
    queues = []
    for qname in names:
        with queue_lock(qname):
            items = prune(qname, load_items(qname))
        pos = positions(items)
        queues.append(
            {
                "queue": qname,
                "items": [public_view(it, pos.get(it["seq"])) for it in items],
            }
        )
    return {"root": str(root), "queues": queues}


def cancel(item_id: str) -> dict[str, Any]:
    name, seq = parse_item_id(item_id)
    with queue_lock(name):
        items = prune(name, load_items(name))
        item = next((it for it in items if it["seq"] == seq), None)
        if item is None:
            raise QueueError(f"unknown work item {item_id!r}")
        if item.get("state") == "queued":
            item.update(state="cancelled", exit_code=EXIT_CANCELLED, finished_at=time.time())
            save_item(item)
        elif item.get("state") == "running" and item.get("runner_pid"):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(int(item["runner_pid"]), signal.SIGTERM)
    return public_view(item)


def queue_disabled() -> bool:
    return os.environ.get(ENV_SWITCH, "").strip().lower() in ("off", "0", "false", "no")


def ensure_queued(label: str | None = None, timeout: float | None = None) -> None:
    """Re-run the current script through the `test` queue, then exit."""
    if queue_disabled() or os.environ.get(ENV_ITEM) == TEST_QUEUE:
        return
    command = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    script = os.path.basename(sys.argv[0])
    sub = next((a for a in sys.argv[1:] if not a.startswith("-")), "")
    try:
        code = run(TEST_QUEUE, command, cwd=os.getcwd(), timeout=timeout, label=label or f"{script} {sub}".strip())
    except QueueError as exc:
        note_stderr(str(exc))
        code = EXIT_USAGE
    sys.exit(code)


if __name__ == "__main__":
    SCRIPT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if SCRIPT_ROOT not in sys.path:
        sys.path.insert(0, SCRIPT_ROOT)
    if sys.argv[1:2] == ["_runner"]:
        sys.exit(run_item(sys.argv[2], int(sys.argv[3])))
    sys.exit(EXIT_USAGE)
