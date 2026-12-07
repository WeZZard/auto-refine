#!/usr/bin/env python3
"""One-slot, first-in-first-out work queues for auto-refine (AR-14).

Two kinds of queue share one implementation:

- ``test``: the machine-global test-time queue shared by every auto-refine
  session in every agent runtime on this machine.
- ``merge-<hash>``: one merge queue per merge target (repository + branch).

A work item is one command with its working directory, inherited environment,
label and time limit. Each item is run by its own detached runner process, so a
caller's tool-call timeout cannot kill it. Callers never hold a lock: they
``submit`` and later ``wait`` (or ``run``, which does both).

CLI:
  work_queue.py submit [--merge-target REPO BRANCH] [--cwd DIR] [--timeout SEC] [--label TEXT] -- CMD...
  work_queue.py wait ID [--timeout SEC] [--no-log]
  work_queue.py run [--merge-target REPO BRANCH] [--cwd DIR] [--timeout SEC] [--label TEXT] -- CMD...
  work_queue.py status [ID] [--merge-target REPO BRANCH] [--all]
  work_queue.py cancel ID

Exit codes of ``wait`` / ``run``: the command's own exit code; 124 when the item
hit its time limit; 130 when it was cancelled; 69 when its runner died
(abandoned); 75 when ``wait --timeout`` expired while the item continues;
2 for usage errors, including ``submit`` into the queue the caller is already
running inside.

Environment:
  AUTO_REFINE_QUEUE_ROOT   queue root directory override.
  AUTO_REFINE_QUEUE=off    make ensure_queued() run work directly.
  AUTO_REFINE_QUEUE_ITEM   set inside a running item to its queue name.
"""

from __future__ import annotations

import argparse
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
from typing import Any, Dict, Iterator, List, Optional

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
    """Return the canonical hardware host UUID on macOS or a stable fallback elsewhere.

    Strictly read-only and never touches the queue root directory.
    """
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


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------


def queue_root() -> Path:
    override = os.environ.get(ENV_ROOT)
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "AutoRefine" / "queues"
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state_home) / "auto-refine" / "queues"


def merge_queue_name(repo: str, branch: str) -> str:
    """Name of the merge queue for one target repository and branch.

    Worktrees of one repository share a common git directory, so they resolve to
    the same merge queue for the same branch.
    """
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


def parse_item_id(item_id: str) -> tuple:
    name, sep, seq = item_id.rpartition(".")
    if not sep or not name or not seq.isdigit():
        raise QueueError(f"invalid work item ID {item_id!r}; expected <queue>.<seq>")
    return name, int(seq)


def item_paths(name: str, seq: int) -> Dict[str, Path]:
    base = items_dir(name) / f"{seq:08d}"
    return {
        "json": base.with_suffix(".json"),
        "log": base.with_suffix(".log"),
        "hb": base.with_suffix(".hb"),
        "runner_log": base.with_suffix(".runner.log"),
    }


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def queue_lock(name: str) -> Iterator[None]:
    """Short critical section for reading and changing a queue's items.

    Never held while a command runs.
    """
    qdir = queue_dir(name)
    items_dir(name).mkdir(parents=True, exist_ok=True)
    with open(qdir / "queue.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def read_item(name: str, seq: int) -> Optional[Dict[str, Any]]:
    path = item_paths(name, seq)["json"]
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def load_items(name: str) -> List[Dict[str, Any]]:
    out = []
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


def save_item(item: Dict[str, Any]) -> None:
    write_json_atomic(item_paths(item["queue"], item["seq"])["json"], item)


# ---------------------------------------------------------------------------
# Liveness, pruning and ordering (call under queue_lock)
# ---------------------------------------------------------------------------


def pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def runner_alive(item: Dict[str, Any], now: float) -> bool:
    hb = item_paths(item["queue"], item["seq"])["hb"]
    try:
        last = hb.stat().st_mtime
    except OSError:
        last = None
    if item.get("runner_pid") is None or last is None:
        # The runner has not started yet; allow it a grace period.
        return now - float(item.get("submitted_at", now)) < HEARTBEAT_STALE_SEC
    return pid_alive(item["runner_pid"]) and now - last < HEARTBEAT_STALE_SEC


def prune(name: str, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    now = time.time()
    kept = []
    for item in items:
        state = item.get("state")
        if state in ("queued", "running") and not runner_alive(item, now):
            if item.get("pgid"):
                # The runner died; stop the command it started so it cannot
                # keep using the slot's resources.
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


def positions(items: List[Dict[str, Any]]) -> Dict[int, int]:
    """0 for the running item, 1.. for queued items in submission order."""
    pos: Dict[int, int] = {}
    n = 0
    for item in items:
        if item.get("state") == "running":
            pos[item["seq"]] = 0
    for item in items:
        if item.get("state") == "queued":
            n += 1
            pos[item["seq"]] = n
    return pos


def public_view(item: Dict[str, Any], position: Optional[int] = None) -> Dict[str, Any]:
    view = {k: item.get(k) for k in (
        "id", "queue", "label", "state", "exit_code", "cwd", "command", "timeout_sec",
        "submitted_at", "started_at", "finished_at", "runner_pid", "submitter_pid", "log",
    )}
    if position is not None:
        view["position"] = position
    return view


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------


def submit(name: str, command: List[str], cwd: Optional[str] = None, timeout: Optional[float] = None,
           label: Optional[str] = None) -> Dict[str, Any]:
    if not command:
        raise QueueError("no command given; put it after `--`")
    if os.environ.get(ENV_ITEM) == name:
        raise QueueError(
            f"already running inside a {name!r} work item; use `run` to run nested work inline"
        )
    cwd = os.path.abspath(cwd or os.getcwd())
    if timeout is None:
        timeout = DEFAULT_TIMEOUTS[queue_kind(name)]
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
            "cwd": cwd,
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
                [sys.executable, os.path.abspath(__file__), "_runner", name, str(seq)],
                stdin=subprocess.DEVNULL, stdout=rlog, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True,
            )
        item["runner_pid"] = proc.pid
        save_item(item)
        pos = positions(prune(name, load_items(name))).get(seq)
    return public_view(item, pos)


# ---------------------------------------------------------------------------
# Runner (detached, one per item)
# ---------------------------------------------------------------------------


def _heartbeat(path: Path, stop: threading.Event) -> None:
    while not stop.is_set():
        with contextlib.suppress(OSError):
            path.touch()
        stop.wait(HEARTBEAT_INTERVAL_SEC)


def _terminate_group(proc: subprocess.Popen) -> None:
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
        # Wait for our turn.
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
                    mine["command"], cwd=mine["cwd"], env=env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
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
                            log.write(f"\n[work-queue] time limit of {timeout:g}s reached; terminating\n".encode("utf-8"))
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


# ---------------------------------------------------------------------------
# Wait / status / cancel
# ---------------------------------------------------------------------------


def _note(msg: str) -> None:
    print(f"[work-queue] {msg}", file=sys.stderr, flush=True)


def exit_code_for(item: Dict[str, Any]) -> int:
    state = item.get("state")
    if state == "abandoned":
        return EXIT_ABANDONED
    if state == "cancelled":
        return EXIT_CANCELLED
    if state == "timeout":
        return EXIT_TIMEOUT
    code = item.get("exit_code")
    return int(code) if code is not None else 1


def wait(item_id: str, timeout: Optional[float] = None, stream_log: bool = True) -> int:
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
            _note(note)
            last_note = note
        drain()
        if state in TERMINAL_STATES:
            drain()
            code = exit_code_for(item)
            _note(f"{item_id} {state} exit={code}")
            return code
        if deadline is not None and time.time() >= deadline:
            _note(f"{item_id} still {state}; wait limit reached, the item continues")
            return EXIT_WAIT_TIMEOUT
        time.sleep(POLL_INTERVAL_SEC)


def run(name: str, command: List[str], cwd: Optional[str] = None, timeout: Optional[float] = None,
        label: Optional[str] = None) -> int:
    if os.environ.get(ENV_ITEM) == name:
        # Nested work inside a running item of the same queue runs inline, so it
        # can never wait on the slot its own parent holds.
        if not command:
            raise QueueError("no command given; put it after `--`")
        return subprocess.call(command, cwd=cwd or None)
    view = submit(name, command, cwd=cwd, timeout=timeout, label=label)
    _note(f"submitted {view['id']} (log: {view['log']})")
    return wait(view["id"])


def status(name: Optional[str], item_id: Optional[str], all_queues: bool) -> Dict[str, Any]:
    if item_id:
        qname, seq = parse_item_id(item_id)
        with queue_lock(qname):
            items = prune(qname, load_items(qname))
        item = next((it for it in items if it["seq"] == seq), None)
        if item is None:
            raise QueueError(f"unknown work item {item_id!r}")
        return public_view(item, positions(items).get(seq))
    root = queue_root()
    names = sorted(p.name for p in root.iterdir() if p.is_dir()) if all_queues and root.is_dir() else [name or TEST_QUEUE]
    queues = []
    for qname in names:
        with queue_lock(qname):
            items = prune(qname, load_items(qname))
        pos = positions(items)
        meta_path = queue_dir(qname) / "meta.json"
        meta = {}
        with contextlib.suppress(OSError, ValueError):
            meta = json.loads(meta_path.read_text())
        queues.append({
            "queue": qname,
            "target": meta or None,
            "items": [public_view(it, pos.get(it["seq"])) for it in items],
        })
    return {"root": str(root), "queues": queues}


def cancel(item_id: str) -> Dict[str, Any]:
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


# ---------------------------------------------------------------------------
# Skill integration
# ---------------------------------------------------------------------------


def queue_disabled() -> bool:
    return os.environ.get(ENV_SWITCH, "").strip().lower() in ("off", "0", "false", "no")


def ensure_queued(label: Optional[str] = None, timeout: Optional[float] = None) -> None:
    """Re-run the current script through the ``test`` queue, then exit.

    Returns without doing anything when queueing is disabled or when this
    process already runs inside a ``test`` work item.
    """
    if queue_disabled() or os.environ.get(ENV_ITEM) == TEST_QUEUE:
        return
    command = [sys.executable, os.path.abspath(sys.argv[0])] + sys.argv[1:]
    script = os.path.basename(sys.argv[0])
    sub = next((a for a in sys.argv[1:] if not a.startswith("-")), "")
    try:
        code = run(TEST_QUEUE, command, cwd=os.getcwd(), timeout=timeout,
                   label=label or f"{script} {sub}".strip())
    except QueueError as exc:
        _note(str(exc))
        code = EXIT_USAGE
    sys.exit(code)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _resolve_queue(args: argparse.Namespace) -> str:
    target = getattr(args, "merge_target", None)
    if not target:
        return TEST_QUEUE
    repo, branch = target
    name = merge_queue_name(repo, branch)
    meta_path = queue_dir(name) / "meta.json"
    if not meta_path.exists():
        queue_dir(name).mkdir(parents=True, exist_ok=True)
        write_json_atomic(meta_path, {"kind": "merge", "repo": os.path.realpath(repo), "branch": branch})
    return name


def _split_command(argv: List[str]) -> tuple:
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1:]
    return argv, []


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_runner"]:
        return run_item(argv[1], int(argv[2]))
    own, command = _split_command(argv)

    parser = argparse.ArgumentParser(description="auto-refine one-slot FIFO work queues (test and per-target merge).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_target(p: argparse.ArgumentParser) -> None:
        p.add_argument("--merge-target", nargs=2, metavar=("REPO", "BRANCH"),
                       help="Use the merge queue of this repository and branch instead of the test queue.")

    for cmd_name in ("submit", "run"):
        p = sub.add_parser(cmd_name)
        add_target(p)
        p.add_argument("--cwd", default=None)
        p.add_argument("--timeout", type=float, default=None,
                       help="Time limit for the command in seconds (0 disables). Default: 3600 test, 1800 merge.")
        p.add_argument("--label", default=None)
    p = sub.add_parser("wait")
    p.add_argument("id")
    p.add_argument("--timeout", type=float, default=None, help="Stop waiting after this many seconds (exit 75).")
    p.add_argument("--no-log", action="store_true", help="Do not stream the item's output.")
    p = sub.add_parser("status")
    p.add_argument("id", nargs="?")
    add_target(p)
    p.add_argument("--all", action="store_true", help="Show every queue under the queue root.")
    p = sub.add_parser("cancel")
    p.add_argument("id")
    sub.add_parser("host-id", help="Print the canonical hardware host identifier as JSON without touching queues.")

    args = parser.parse_args(own)
    try:
        if args.cmd == "host-id":
            print(json.dumps({"host_id": host_machine_id(), "platform": sys.platform}, indent=2))
            return 0
        if args.cmd == "submit":
            print(json.dumps(submit(_resolve_queue(args), command, args.cwd, args.timeout, args.label), indent=2))
            return 0
        if args.cmd == "run":
            return run(_resolve_queue(args), command, args.cwd, args.timeout, args.label)
        if args.cmd == "wait":
            return wait(args.id, args.timeout, stream_log=not args.no_log)
        if args.cmd == "status":
            name = None if args.id else _resolve_queue(args)
            print(json.dumps(status(name, args.id, args.all), indent=2))
            return 0
        if args.cmd == "cancel":
            print(json.dumps(cancel(args.id), indent=2))
            return 0
    except QueueError as exc:
        _note(str(exc))
        return EXIT_USAGE
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
