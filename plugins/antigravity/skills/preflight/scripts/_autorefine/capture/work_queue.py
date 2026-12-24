"""Machine-local FIFO test queue and per-branch merge queue store and runner (Layer 1)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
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

if __name__ == "__main__":
    _scripts_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    if _scripts_root not in sys.path:
        sys.path.insert(0, _scripts_root)

from _autorefine.common import load_json, locked_file, save_json

TEST_QUEUE = "test"
DEFAULT_TIMEOUTS = {"test": 3600.0, "merge": 1800.0}
HEARTBEAT_INTERVAL_SEC, HEARTBEAT_STALE_SEC, POLL_INTERVAL_SEC = 2.0, 30.0, 0.5
RETENTION_SEC, TERM_GRACE_SEC = 86400.0, 10.0
TERMINAL_STATES = {"done", "timeout", "cancelled", "abandoned"}
EXIT_TIMEOUT, EXIT_CANCELLED, EXIT_ABANDONED, EXIT_WAIT_TIMEOUT, EXIT_USAGE = 124, 130, 69, 75, 2
ENV_ROOT, ENV_SWITCH, ENV_ITEM, ENV_ITEM_ID = (
    "AUTO_REFINE_QUEUE_ROOT", "AUTO_REFINE_QUEUE", "AUTO_REFINE_QUEUE_ITEM", "AUTO_REFINE_QUEUE_ITEM_ID"
)
_VIEW_FIELDS = (
    "id", "queue", "label", "state", "exit_code", "cwd", "command",
    "timeout_sec", "submitted_at", "started_at", "finished_at", "runner_pid", "submitter_pid", "log",
)

class QueueError(Exception):
    """A usage or state error reported to the caller with exit code 2."""

def host_machine_id() -> str:
    """Return the canonical hardware host UUID on macOS or a stable fallback elsewhere."""
    if sys.platform == "darwin":
        with contextlib.suppress(Exception):
            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            buf, ts = (ctypes.c_ubyte * 16)(), (ctypes.c_long * 2)(1, 0)
            if libc.gethostuuid(buf, ctypes.byref(ts)) == 0:
                return str(uuid.UUID(bytes=bytes(buf))).upper()
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        with contextlib.suppress(OSError):
            if raw := Path(path).read_text(encoding="utf-8").strip(): return raw.upper()
    return platform.node().strip() or "local"

def queue_root() -> Path:
    if override := os.environ.get(ENV_ROOT):
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "AutoRefine" / "queues"
    return Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")) / "auto-refine" / "queues"

def merge_queue_name(repo: str, branch: str) -> str:
    """Name of the merge queue for one target repository and branch."""
    try:
        out = subprocess.check_output(["git", "-C", repo, "rev-parse", "--git-common-dir"], text=True, stderr=subprocess.PIPE).strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise QueueError(f"--merge-target: {repo!r} is not a git repository ({exc})") from exc
    common = Path(out) if Path(out).is_absolute() else Path(repo) / out
    if not (branch := branch.strip()):
        raise QueueError("--merge-target: branch must not be empty")
    payload = f"{os.path.realpath(common)}\0{branch}".encode("utf-8")
    return f"merge-{hashlib.sha256(payload).hexdigest()[:12]}"

def queue_kind(name: str) -> str: return "merge" if name.startswith("merge-") else "test"
def queue_dir(name: str) -> Path: return queue_root() / name
def items_dir(name: str) -> Path: return queue_dir(name) / "items"
def queue_disabled() -> bool: return os.environ.get(ENV_SWITCH, "").strip().lower() in ("off", "0", "false", "no")
def note_stderr(msg: str) -> None: print(f"[work-queue] {msg}", file=sys.stderr, flush=True)

def parse_item_id(item_id: str) -> tuple[str, int]:
    name, sep, seq = item_id.rpartition(".")
    if not sep or not name or not seq.isdigit():
        raise QueueError(f"invalid work item ID {item_id!r}; expected <queue>.<seq>")
    return name, int(seq)

def item_paths(name: str, seq: int) -> dict[str, Path]:
    base = items_dir(name) / f"{seq:08d}"
    return {"json": base.with_suffix(".json"), "log": base.with_suffix(".log"), "hb": base.with_suffix(".hb"), "runner_log": base.with_suffix(".runner.log")}

@contextlib.contextmanager
def queue_lock(name: str) -> Iterator[None]:
    """Short critical section for reading and changing a queue's items."""
    items_dir(name).mkdir(parents=True, exist_ok=True)
    with locked_file(str(queue_dir(name) / "queue")):
        yield

def write_json_atomic(path: Path, data: dict[str, Any]) -> None: save_json(str(path), data)

def _read_json_safe(path: Path) -> dict[str, Any] | None:
    with contextlib.suppress(OSError, ValueError):
        return load_json(str(path))
    return None

def read_item(name: str, seq: int) -> dict[str, Any] | None: return _read_json_safe(item_paths(name, seq)["json"])
def save_item(item: dict[str, Any]) -> None: write_json_atomic(item_paths(item["queue"], item["seq"])["json"], item)

def load_items(name: str) -> list[dict[str, Any]]:
    idir = items_dir(name)
    if not idir.is_dir():
        return []
    out = [d for p in idir.glob("*.json") if not p.name.startswith(".") and (d := _read_json_safe(p)) is not None]
    out.sort(key=lambda it: it.get("seq", 0))
    return out

inspect_items = load_items

def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH

def heartbeat_stale(item: dict[str, Any], now: float | None = None) -> bool:
    """Return True when an active work item's heartbeat file has aged past `HEARTBEAT_STALE_SEC`."""
    if item.get("state") not in ("queued", "running"):
        return False
    ref_now, last = (time.time() if now is None else now), None
    with contextlib.suppress(OSError):
        last = item_paths(item["queue"], item["seq"])["hb"].stat().st_mtime
    if item.get("runner_pid") is None or last is None:
        return (ref_now - float(item.get("submitted_at", ref_now))) >= HEARTBEAT_STALE_SEC
    return (not pid_alive(item["runner_pid"])) or ((ref_now - last) >= HEARTBEAT_STALE_SEC)

def runner_alive(item: dict[str, Any], now: float) -> bool:
    """Return True while the runner process is alive in the OS process table (or still starting up)."""
    rpid = item.get("runner_pid")
    return pid_alive(rpid) if rpid is not None else (now - float(item.get("submitted_at", now))) < HEARTBEAT_STALE_SEC

def prune(name: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    now, kept = time.time(), []
    for item in items:
        if item.get("state") in ("queued", "running") and not runner_alive(item, now):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                if item.get("pgid"): os.killpg(int(item["pgid"]), signal.SIGKILL)
            item.update(state="abandoned", finished_at=now)
            save_item(item)
        if item.get("state") in TERMINAL_STATES and now - float(item.get("finished_at") or now) > RETENTION_SEC:
            for path in item_paths(name, item["seq"]).values():
                with contextlib.suppress(OSError): path.unlink()
            continue
        kept.append(item)
    return kept

def _pruned_locked(name: str) -> list[dict[str, Any]]:
    with queue_lock(name):
        return prune(name, load_items(name))

def positions(items: list[dict[str, Any]]) -> dict[int, int]:
    """0 for the running item, 1.. for queued items in submission order."""
    pos = {it["seq"]: 0 for it in items if it.get("state") == "running"}
    pos.update({it["seq"]: n for n, it in enumerate((it for it in items if it.get("state") == "queued"), start=1)})
    return pos

def public_view(item: dict[str, Any], position: int | None = None) -> dict[str, Any]:
    view = {k: item.get(k) for k in _VIEW_FIELDS}
    view["heartbeat_stale"] = heartbeat_stale(item)
    if position is not None:
        view["position"] = position
    return view

def submit(name: str, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None) -> dict[str, Any]:
    if not command:
        raise QueueError("no command given; put it after `--`")
    if os.environ.get(ENV_ITEM) == name:
        raise QueueError(f"already running inside a {name!r} work item; use `run` to run nested work inline")
    eff_timeout = DEFAULT_TIMEOUTS[queue_kind(name)] if timeout is None else float(timeout)
    wq_cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "work_queue.py"))
    runner_entry = wq_cli if os.path.isfile(wq_cli) else os.path.abspath(__file__)

    with queue_lock(name):
        seq_path = queue_dir(name) / "next_seq"
        try:
            seq = int(seq_path.read_text().strip() or "1")
        except (OSError, ValueError):
            seq = 1
        seq_path.write_text(f"{seq + 1}\n")
        paths = item_paths(name, seq)
        item = {
            "id": f"{name}.{seq}", "seq": seq, "queue": name, "label": label or os.path.basename(command[0]),
            "command": list(command), "cwd": os.path.abspath(cwd or os.getcwd()), "timeout_sec": eff_timeout,
            "state": "queued", "exit_code": None, "submitted_at": time.time(), "started_at": None,
            "finished_at": None, "submitter_pid": os.getpid(), "runner_pid": None, "log": str(paths["log"]),
        }
        save_item(item)
        paths["log"].touch()
        with open(paths["runner_log"], "ab") as rlog:
            proc = subprocess.Popen(
                [sys.executable, runner_entry, "_runner", name, str(seq)],
                stdin=subprocess.DEVNULL, stdout=rlog, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
            )
        item["runner_pid"] = proc.pid
        save_item(item)
        pos = positions(prune(name, load_items(name))).get(seq)
    return public_view(item, pos)

def _heartbeat(path: Path, stop: threading.Event) -> None:
    while not stop.is_set():
        with contextlib.suppress(OSError): path.touch()
        stop.wait(HEARTBEAT_INTERVAL_SEC)

def _terminate_group(proc: subprocess.Popen[Any]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError): os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=TERM_GRACE_SEC)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError): os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()

def run_item(name: str, seq: int) -> int:
    paths, stop, cancelled = item_paths(name, seq), threading.Event(), threading.Event()
    threading.Thread(target=_heartbeat, args=(paths["hb"], stop), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: cancelled.set())
    signal.signal(signal.SIGINT, lambda *_: cancelled.set())

    def _update_mine(fallback: dict[str, Any], **fields: Any) -> None:
        with queue_lock(name):
            cur = read_item(name, seq) or fallback
            cur.update(fields)
            save_item(cur)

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
                head = next((it for it in items if it.get("state") == "queued"), None)
                if not any(it.get("state") == "running" for it in items) and head is not None and head["seq"] == seq:
                    mine.update(state="running", started_at=time.time(), runner_pid=os.getpid())
                    save_item(mine)
                    break
            time.sleep(POLL_INTERVAL_SEC)

        env, timeout = {**os.environ, ENV_ITEM: name, ENV_ITEM_ID: mine["id"]}, float(mine.get("timeout_sec") or 0)
        state, code = "done", 127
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
                log.flush()
            else:
                _update_mine(mine, pgid=proc.pid)
                deadline, code = (time.time() + timeout if timeout > 0 else None), None
                while code is None:
                    try:
                        code = proc.wait(timeout=POLL_INTERVAL_SEC)
                    except subprocess.TimeoutExpired:
                        if cancelled.is_set() or (deadline is not None and time.time() >= deadline):
                            if not cancelled.is_set():
                                log.write(f"\n[work-queue] time limit of {timeout:g}s reached; terminating\n".encode("utf-8"))
                                log.flush()
                            _terminate_group(proc)
                            state, code = ("cancelled", EXIT_CANCELLED) if cancelled.is_set() else ("timeout", EXIT_TIMEOUT)
        _update_mine(mine, state=state, exit_code=code, finished_at=time.time())
        return 0
    finally:
        stop.set()

def exit_code_for(item: dict[str, Any]) -> int:
    if (mapped := {"abandoned": EXIT_ABANDONED, "cancelled": EXIT_CANCELLED, "timeout": EXIT_TIMEOUT}.get(item.get("state"))) is not None:
        return mapped
    return int(item["exit_code"]) if item.get("exit_code") is not None else 1

def wait(item_id: str, timeout: float | None = None, stream_log: bool = True) -> int:
    name, seq = parse_item_id(item_id)
    log_path = item_paths(name, seq)["log"]
    if read_item(name, seq) is None:
        raise QueueError(f"unknown work item {item_id!r}")
    deadline, offset, last_note = (time.time() + timeout if timeout else None), 0, None

    while True:
        items = _pruned_locked(name)
        if (item := next((it for it in items if it["seq"] == seq), None) or read_item(name, seq)) is None:
            raise QueueError(f"work item {item_id!r} disappeared")
        state = item.get("state")
        note = f"{item_id} queued at position {positions(items).get(seq)}" if state == "queued" else (f"{item_id} running" if state == "running" else None)
        if note and note != last_note:
            note_stderr(note)
            last_note = note
        if stream_log:
            with contextlib.suppress(OSError):
                with open(log_path, "rb") as fh:
                    fh.seek(offset)
                    if chunk := fh.read():
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                        offset += len(chunk)
        if state in TERMINAL_STATES:
            code = exit_code_for(item)
            note_stderr(f"{item_id} {state} exit={code}")
            return code
        if deadline is not None and time.time() >= deadline:
            note_stderr(f"{item_id} still {state}; wait limit reached, the item continues")
            return EXIT_WAIT_TIMEOUT
        time.sleep(POLL_INTERVAL_SEC)

def run(name: str, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None) -> int:
    if os.environ.get(ENV_ITEM) == name:
        if not command:
            raise QueueError("no command given; put it after `--`")
        return subprocess.call(command, cwd=cwd or None)
    view = submit(name, command, cwd=cwd, timeout=timeout, label=label)
    note_stderr(f"submitted {view['id']} (log: {view['log']})")
    return wait(view["id"])

def _collect_queues(name: str | None, all_queues: bool, *, prune_first: bool, include_target: bool) -> dict[str, Any]:
    root = queue_root()
    names = sorted(p.name for p in root.iterdir() if p.is_dir()) if all_queues and root.is_dir() else [name or TEST_QUEUE]
    queues = []
    for qname in names:
        items = _pruned_locked(qname) if prune_first else inspect_items(qname)
        pos = positions(items)
        entry: dict[str, Any] = {"queue": qname, "items": [public_view(it, pos.get(it["seq"])) for it in items]}
        if include_target:
            entry["target"] = _read_json_safe(queue_dir(qname) / "meta.json") or None
        queues.append(entry)
    return {"root": str(root), "queues": queues}

def status(name: str | None, item_id: str | None, all_queues: bool) -> dict[str, Any]:
    """Return a pure read-only snapshot of queue items without reaping or mutating disk state."""
    if item_id:
        qname, seq = parse_item_id(item_id)
        items = inspect_items(qname)
        if (item := next((it for it in items if it["seq"] == seq), None)) is None:
            raise QueueError(f"unknown work item {item_id!r}")
        return public_view(item, positions(items).get(seq))
    return _collect_queues(name, all_queues, prune_first=False, include_target=True)

def prune_queues(name: str | None, all_queues: bool) -> dict[str, Any]:
    """Explicitly reap dead runners and purge expired terminal work-queue items."""
    return _collect_queues(name, all_queues, prune_first=True, include_target=False)

def cancel(item_id: str) -> dict[str, Any]:
    name, seq = parse_item_id(item_id)
    with queue_lock(name):
        if (item := next((it for it in prune(name, load_items(name)) if it["seq"] == seq), None)) is None:
            raise QueueError(f"unknown work item {item_id!r}")
        if item.get("state") == "queued":
            item.update(state="cancelled", exit_code=EXIT_CANCELLED, finished_at=time.time())
            save_item(item)
        elif item.get("state") == "running" and item.get("runner_pid"):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(int(item["runner_pid"]), signal.SIGTERM)
    return public_view(item)

def ensure_queued(label: str | None = None, timeout: float | None = None) -> None:
    """Re-run the current script through the `test` queue, then exit."""
    if queue_disabled() or os.environ.get(ENV_ITEM) == TEST_QUEUE:
        return
    command = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    sub = next((a for a in sys.argv[1:] if not a.startswith("-")), "")
    try:
        code = run(TEST_QUEUE, command, cwd=os.getcwd(), timeout=timeout, label=label or f"{os.path.basename(sys.argv[0])} {sub}".strip())
    except QueueError as exc:
        note_stderr(str(exc))
        code = EXIT_USAGE
    sys.exit(code)

if __name__ == "__main__":
    sys.exit(run_item(sys.argv[2], int(sys.argv[3])) if sys.argv[1:2] == ["_runner"] else EXIT_USAGE)
