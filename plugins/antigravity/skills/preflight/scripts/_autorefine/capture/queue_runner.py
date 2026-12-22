"""FIFO work-queue submission, detached background runner, waiting, status, and cancellation."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from _autorefine.capture.queue_store import (
    DEFAULT_TIMEOUTS,
    ENV_ITEM,
    ENV_ITEM_ID,
    ENV_SWITCH,
    EXIT_ABANDONED,
    EXIT_CANCELLED,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    EXIT_WAIT_TIMEOUT,
    HEARTBEAT_INTERVAL_SEC,
    POLL_INTERVAL_SEC,
    TERM_GRACE_SEC,
    TERMINAL_STATES,
    TEST_QUEUE,
    QueueError,
    inspect_items,
    item_paths,
    load_items,
    parse_item_id,
    positions,
    prune,
    public_view,
    queue_dir,
    queue_kind,
    queue_lock,
    queue_root,
    read_item,
    save_item,
)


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
