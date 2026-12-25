"""Machine-local FIFO test queue and per-branch merge queue store and runner (Layer 1)."""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

if __name__ == "__main__":
    _scripts_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if _scripts_root not in sys.path:
        sys.path.insert(0, _scripts_root)

from _autorefine.primitives import atomic_write_text, load_json, locked_file, save_json

TEST_QUEUE = "test"
DEFAULT_TIMEOUTS = {"test": 3600.0, "merge": 1800.0}
HEARTBEAT_INTERVAL_SEC, HEARTBEAT_STALE_SEC, POLL_INTERVAL_SEC = 2.0, 30.0, 0.5
RETENTION_SEC, TERM_GRACE_SEC = 86400.0, 10.0
TERMINAL_STATES = {"done", "timeout", "cancelled", "abandoned"}
EXIT_TIMEOUT, EXIT_CANCELLED, EXIT_ABANDONED, EXIT_WAIT_TIMEOUT, EXIT_USAGE = 124, 130, 69, 75, 2
ENV_ROOT, ENV_SWITCH, ENV_ITEM, ENV_ITEM_ID = (
    "AUTO_REFINE_QUEUE_ROOT", "AUTO_REFINE_QUEUE", "AUTO_REFINE_QUEUE_ITEM", "AUTO_REFINE_QUEUE_ITEM_ID",
)
_VIEW_FIELDS = (
    "id", "queue", "label", "state", "exit_code", "cwd", "command",
    "timeout_sec", "submitted_at", "started_at", "finished_at", "runner_pid", "submitter_pid", "log",
)
_STATE_EXIT_CODES = {"abandoned": EXIT_ABANDONED, "cancelled": EXIT_CANCELLED, "timeout": EXIT_TIMEOUT}


class QueueError(Exception):
    """A usage or state error reported to the caller with exit code 2."""


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def note_stderr(msg: str) -> None:
    print(f"[work-queue] {msg}", file=sys.stderr, flush=True)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    with contextlib.suppress(OSError, ValueError):
        return load_json(str(path))
    return None


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


def _heartbeat_loop(path: Path, stop: threading.Event) -> None:
    while not stop.is_set():
        with contextlib.suppress(OSError):
            path.touch()
        stop.wait(HEARTBEAT_INTERVAL_SEC)


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_group(proc: subprocess.Popen[Any]) -> None:
    pgid = proc.pid
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + TERM_GRACE_SEC
    try:
        proc.wait(timeout=TERM_GRACE_SEC)
    except subprocess.TimeoutExpired:
        pass
    while time.monotonic() < deadline and _pgid_alive(pgid):
        time.sleep(0.02)
    if proc.poll() is None or _pgid_alive(pgid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)
        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline and _pgid_alive(pgid):
            time.sleep(0.02)


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


_CANONICAL_ITEM_FILE_RE = re.compile(r"^([0-9]{8})\.json$")


class QueueStore:
    """Persistent file-backed store, locking, retention pruning, and heartbeat checks for one queue."""

    def __init__(
        self, queue_name: str = TEST_QUEUE, *, writer: Callable[[Path, dict[str, Any]], None] | None = None
    ) -> None:
        clean_name = str(queue_name or "").strip()
        if not clean_name:
            raise QueueError("queue_name must be a non-empty string")
        self.queue_name = clean_name
        self._writer = writer or self.write_json_atomic

    @classmethod
    def host_machine_id(cls) -> str:
        """Return the canonical hardware host UUID on macOS or a stable fallback elsewhere."""
        if sys.platform == "darwin":
            with contextlib.suppress(Exception):
                libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
                buf = (ctypes.c_ubyte * 16)()
                ts = (ctypes.c_long * 2)(1, 0)
                if libc.gethostuuid(buf, ctypes.byref(ts)) == 0:
                    return str(uuid.UUID(bytes=bytes(buf))).upper()

        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            with contextlib.suppress(OSError):
                raw = Path(path).read_text(encoding="utf-8").strip()
                if raw:
                    return raw.upper()
        return platform.node().strip() or "local"

    @classmethod
    def queue_root(cls) -> Path:
        override = os.environ.get(ENV_ROOT)
        if override:
            return Path(override).expanduser()
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "AutoRefine" / "queues"
        state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
        return Path(state_home) / "auto-refine" / "queues"

    @classmethod
    def merge_queue_name(cls, repo: str, branch: str) -> str:
        """Name of the merge queue for one target repository and branch."""
        try:
            out = subprocess.check_output(
                ["git", "-C", repo, "rev-parse", "--git-common-dir"], text=True, stderr=subprocess.PIPE
            ).strip()
        except (OSError, subprocess.CalledProcessError) as exc:
            raise QueueError(f"--merge-target: {repo!r} is not a git repository ({exc})") from exc

        common = Path(out) if Path(out).is_absolute() else Path(repo) / out
        clean_branch = branch.strip()
        if not clean_branch:
            raise QueueError("--merge-target: branch must not be empty")
        payload = f"{os.path.realpath(common)}\0{clean_branch}".encode("utf-8")
        return f"merge-{hashlib.sha256(payload).hexdigest()[:12]}"

    @classmethod
    def queue_kind(cls, name: str) -> str:
        return "merge" if name.startswith("merge-") else "test"

    @classmethod
    def queue_disabled(cls) -> bool:
        return os.environ.get(ENV_SWITCH, "").strip().lower() in ("off", "0", "false", "no")

    @classmethod
    def parse_item_id(cls, item_id: str) -> tuple[str, int]:
        name, sep, seq = item_id.rpartition(".")
        if not sep or not name or not seq.isdigit():
            raise QueueError(f"invalid work item ID {item_id!r}; expected <queue>.<seq>")
        return name, int(seq)

    @classmethod
    def write_json_atomic(cls, path: Path, data: dict[str, Any]) -> None:
        save_json(str(path), data)

    @classmethod
    def positions(cls, items: list[dict[str, Any]]) -> dict[int, int]:
        """Return 0 for the running item and 1..N for queued items in submission order."""
        pos = {it["seq"]: 0 for it in items if it.get("state") == "running"}
        for rank, item in enumerate((it for it in items if it.get("state") == "queued"), start=1):
            pos[item["seq"]] = rank
        return pos

    @classmethod
    def heartbeat_stale(cls, item: dict[str, Any], now: float | None = None) -> bool:
        """Return True when an active work item's heartbeat file has aged past `HEARTBEAT_STALE_SEC`."""
        if item.get("state") not in ("queued", "running"):
            return False
        ref_now = time.time() if now is None else now
        last_hb: float | None = None
        with contextlib.suppress(OSError):
            last_hb = cls(item["queue"]).item_paths(item["seq"])["hb"].stat().st_mtime
        if item.get("runner_pid") is None or last_hb is None:
            return (ref_now - float(item.get("submitted_at", ref_now))) >= HEARTBEAT_STALE_SEC
        return (not pid_alive(item["runner_pid"])) or ((ref_now - last_hb) >= HEARTBEAT_STALE_SEC)

    @classmethod
    def runner_alive(cls, item: dict[str, Any], now: float) -> bool:
        """Return True while the runner process is alive in the OS process table (or still starting up)."""
        runner_pid = item.get("runner_pid")
        if runner_pid is not None:
            return pid_alive(runner_pid)
        return (now - float(item.get("submitted_at", now))) < HEARTBEAT_STALE_SEC

    @classmethod
    def public_view(cls, item: dict[str, Any], position: int | None = None) -> dict[str, Any]:
        view = {field: item.get(field) for field in _VIEW_FIELDS}
        view["heartbeat_stale"] = cls.heartbeat_stale(item)
        if position is not None:
            view["position"] = position
        return view

    @property
    def queue_dir(self) -> Path:
        return self.queue_root() / self.queue_name

    @property
    def items_dir(self) -> Path:
        return self.queue_dir / "items"

    def item_paths(self, seq: int) -> dict[str, Path]:
        base = self.items_dir / f"{seq:08d}"
        return {
            "json": base.with_suffix(".json"), "log": base.with_suffix(".log"),
            "hb": base.with_suffix(".hb"), "runner_log": base.with_suffix(".runner.log"),
        }

    @staticmethod
    def _canonical_seq_from_path(path: Path) -> int | None:
        match = _CANONICAL_ITEM_FILE_RE.match(path.name)
        if not match:
            return None
        seq = int(match.group(1))
        return seq if seq >= 1 else None

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Thread-safe, per-thread re-entrant critical section for reading and changing this queue's items."""
        self.items_dir.mkdir(parents=True, exist_ok=True)
        with locked_file(str(self.queue_dir / "queue")):
            yield

    def read_item(self, seq: int) -> dict[str, Any] | None:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            return None
        data = _read_json_safe(self.item_paths(seq)["json"])
        if data is None:
            return None
        try:
            self._validate_item_ownership(data, expected_seq=seq)
        except QueueError:
            return None
        return data

    def _validate_item_ownership(self, item: dict[str, Any], *, expected_seq: int | None = None) -> int:
        item_queue = str(item.get("queue") or "").strip()
        if item_queue != self.queue_name:
            raise QueueError(
                f"Refusing to write item for queue {item_queue!r} through QueueStore({self.queue_name!r})"
            )
        seq = item.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise QueueError(f"Invalid item sequence number {seq!r} for queue {self.queue_name!r}")
        if expected_seq is not None and seq != expected_seq:
            raise QueueError(
                f"Refusing to write seq={seq} while updating seq={expected_seq} in queue {self.queue_name!r}"
            )
        expected_id = f"{self.queue_name}.{seq}"
        raw_id = str(item.get("id") or "").strip()
        if raw_id != expected_id:
            raise QueueError(
                f"Item id {raw_id!r} does not match expected queue identity {expected_id!r}"
            )
        return seq

    def write_item(self, item: dict[str, Any]) -> None:
        with self.lock():
            seq = self._validate_item_ownership(item)
            self._writer(self.item_paths(seq)["json"], item)

    def save_item(self, item: dict[str, Any]) -> None:
        """Persist an item through this queue store under lock after validating queue identity."""
        self.write_item(item)

    def _highest_existing_seq(self) -> int:
        highest = 0
        if self.items_dir.is_dir():
            for path in self.items_dir.iterdir():
                if not path.is_file():
                    continue
                canonical_seq = self._canonical_seq_from_path(path)
                if canonical_seq is not None:
                    highest = max(highest, canonical_seq)
        return highest

    def allocate_seq(self) -> int:
        with self.lock():
            seq_path = self.queue_dir / "next_seq"
            parsed = 0
            try:
                raw_val = int(seq_path.read_text(encoding="utf-8").strip())
                if raw_val >= 1:
                    parsed = raw_val
            except (OSError, ValueError):
                parsed = 0
            seq = max(parsed, self._highest_existing_seq() + 1)
            atomic_write_text(str(seq_path), f"{seq + 1}\n")
            return seq

    def load_items(self) -> list[dict[str, Any]]:
        if not self.items_dir.is_dir():
            return []
        loaded: list[dict[str, Any]] = []
        for path in sorted(self.items_dir.iterdir()):
            if not path.is_file():
                continue
            canonical_seq = self._canonical_seq_from_path(path)
            if canonical_seq is None:
                continue
            data = _read_json_safe(path)
            if data is None:
                continue
            try:
                self._validate_item_ownership(data, expected_seq=canonical_seq)
            except QueueError:
                continue
            loaded.append(data)
        loaded.sort(key=lambda it: it.get("seq", 0))
        return loaded

    def prune(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self.lock():
            now = time.time()
            kept: list[dict[str, Any]] = []
            for item in items:
                seq = self._validate_item_ownership(item)
                canonical = self.read_item(seq)
                if canonical is None:
                    continue
                if canonical.get("state") in ("queued", "running") and not self.runner_alive(canonical, now):
                    if canonical.get("pgid"):
                        with contextlib.suppress(ProcessLookupError, PermissionError):
                            os.killpg(int(canonical["pgid"]), signal.SIGKILL)
                    canonical.update(state="abandoned", finished_at=now)
                    self.write_item(canonical)

                if canonical.get("state") in TERMINAL_STATES and now - float(canonical.get("finished_at") or now) > RETENTION_SEC:
                    for path in self.item_paths(seq).values():
                        with contextlib.suppress(OSError):
                            path.unlink()
                    continue
                kept.append(canonical)
            return kept

    def pruned_items(self) -> list[dict[str, Any]]:
        with self.lock():
            return self.prune(self.load_items())

    def read_target_meta(self) -> dict[str, Any] | None:
        return _read_json_safe(self.queue_dir / "meta.json") or None

    def update_item(self, seq: int, fallback: dict[str, Any], **fields: Any) -> None:
        with self.lock():
            current = self.read_item(seq) or dict(fallback)
            current.update(fields)
            self._validate_item_ownership(current, expected_seq=seq)
            self.write_item(current)


class WorkQueueRunner:
    """Submits, schedules, executes, waits on, cancels, and inspects FIFO work queue items."""

    def __init__(self, queue_name: str = TEST_QUEUE) -> None:
        self.queue_name = queue_name
        self.store = QueueStore(queue_name)

    @classmethod
    def exit_code_for(cls, item: dict[str, Any]) -> int:
        mapped = _STATE_EXIT_CODES.get(item.get("state") or "")
        if mapped is not None:
            return mapped
        return int(item["exit_code"]) if item.get("exit_code") is not None else 1

    def submit(
        self, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None
    ) -> dict[str, Any]:
        if not command:
            raise QueueError("no command given; put it after `--`")
        if os.environ.get(ENV_ITEM) == self.queue_name:
            raise QueueError(
                f"already running inside a {self.queue_name!r} work item; use `run` to run nested work inline"
            )

        eff_timeout = DEFAULT_TIMEOUTS[QueueStore.queue_kind(self.queue_name)] if timeout is None else float(timeout)
        cli_entry = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "autorefine.py"))

        with self.store.lock():
            seq = self.store.allocate_seq()
            paths = self.store.item_paths(seq)
            item: dict[str, Any] = {
                "id": f"{self.queue_name}.{seq}", "seq": seq, "queue": self.queue_name,
                "label": label or os.path.basename(command[0]), "command": list(command),
                "cwd": os.path.abspath(cwd or os.getcwd()), "timeout_sec": eff_timeout,
                "state": "queued", "exit_code": None, "submitted_at": time.time(),
                "started_at": None, "finished_at": None, "submitter_pid": os.getpid(),
                "runner_pid": None, "log": str(paths["log"]),
            }
            self.store.save_item(item)
            paths["log"].touch()
            with open(paths["runner_log"], "ab") as rlog:
                proc = subprocess.Popen(
                    ([sys.executable, cli_entry, "work-queue", "_runner", self.queue_name, str(seq)] if os.path.isfile(cli_entry) else [sys.executable, os.path.abspath(__file__), "_runner", self.queue_name, str(seq)]),
                    stdin=subprocess.DEVNULL, stdout=rlog, stderr=subprocess.STDOUT,
                    start_new_session=True, close_fds=True,
                )
            item["runner_pid"] = proc.pid
            self.store.save_item(item)
            pos = QueueStore.positions(self.store.prune(self.store.load_items())).get(seq)

        return QueueStore.public_view(item, pos)

    def _wait_for_turn(self, seq: int, cancelled: threading.Event) -> dict[str, Any] | None:
        while True:
            with self.store.lock():
                items = self.store.prune(self.store.load_items())
                mine = next((it for it in items if it["seq"] == seq), None)
                if mine is None or mine.get("state") != "queued":
                    return None
                if cancelled.is_set():
                    mine.update(state="cancelled", exit_code=EXIT_CANCELLED, finished_at=time.time())
                    self.store.save_item(mine)
                    return None

                has_running = any(it.get("state") == "running" for it in items)
                head = next((it for it in items if it.get("state") == "queued"), None)
                if not has_running and head is not None and head["seq"] == seq:
                    mine.update(state="running", started_at=time.time(), runner_pid=os.getpid())
                    self.store.save_item(mine)
                    return mine
            time.sleep(POLL_INTERVAL_SEC)

    _LAUNCH_GATE_SCRIPT = (
        "import os, sys\n"
        "fd = int(sys.argv[1])\n"
        "cmd = sys.argv[2:]\n"
        "try:\n"
        "    sig = os.read(fd, 1)\n"
        "finally:\n"
        "    os.close(fd)\n"
        "if sig != b'1':\n"
        "    raise SystemExit(125)\n"
        "try:\n"
        "    os.execvpe(cmd[0], cmd, os.environ)\n"
        "except OSError as exc:\n"
        "    sys.stderr.write(f'[work-queue] failed to start command: {exc}\\n')\n"
        "    sys.stderr.flush()\n"
        "    raise SystemExit(127)\n"
    )

    def _execute_command(
        self, item: dict[str, Any], seq: int, log_path: Path, cancelled: threading.Event
    ) -> tuple[str, int]:
        env = {**os.environ, ENV_ITEM: self.queue_name, ENV_ITEM_ID: item["id"]}
        timeout = float(item.get("timeout_sec") or 0)
        state = "done"

        with open(log_path, "ab") as log:
            r_fd, w_fd = os.pipe()
            os.set_inheritable(r_fd, True)
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-c", self._LAUNCH_GATE_SCRIPT, str(r_fd), *item["command"]],
                    cwd=item["cwd"], env=env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                    pass_fds=(r_fd,),
                )
            except OSError as exc:
                os.close(r_fd)
                os.close(w_fd)
                log.write(f"[work-queue] failed to start command: {exc}\n".encode("utf-8"))
                log.flush()
                return state, 127
            os.close(r_fd)

            try:
                self.store.update_item(seq, item, pgid=proc.pid)
                os.write(w_fd, b"1")
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(w_fd)
                _terminate_group(proc)
                raise
            with contextlib.suppress(OSError):
                os.close(w_fd)

            deadline = time.time() + timeout if timeout > 0 else None
            code: int | None = None
            while code is None:
                try:
                    code = proc.wait(timeout=POLL_INTERVAL_SEC)
                except subprocess.TimeoutExpired:
                    timed_out = deadline is not None and time.time() >= deadline
                    if not cancelled.is_set() and not timed_out:
                        continue
                    if not cancelled.is_set():
                        log.write(f"\n[work-queue] time limit of {timeout:g}s reached; terminating\n".encode("utf-8"))
                        log.flush()
                    _terminate_group(proc)
                    if cancelled.is_set():
                        state, code = "cancelled", EXIT_CANCELLED
                    else:
                        state, code = "timeout", EXIT_TIMEOUT
        return state, code

    def run_item(self, seq: int) -> int:
        paths = self.store.item_paths(seq)
        stop = threading.Event()
        cancelled = threading.Event()
        threading.Thread(target=_heartbeat_loop, args=(paths["hb"], stop), daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *_: cancelled.set())
        signal.signal(signal.SIGINT, lambda *_: cancelled.set())

        try:
            mine = self._wait_for_turn(seq, cancelled)
            if mine is None:
                return 0
            # Log file is closed and flushed before publishing terminal state.
            state, code = self._execute_command(mine, seq, paths["log"], cancelled)
            self.store.update_item(seq, mine, state=state, exit_code=code, finished_at=time.time())
            return 0
        finally:
            stop.set()

    def run(
        self, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None
    ) -> int:
        if os.environ.get(ENV_ITEM) == self.queue_name:
            if not command:
                raise QueueError("no command given; put it after `--`")
            return subprocess.call(command, cwd=cwd or None)
        view = self.submit(command, cwd=cwd, timeout=timeout, label=label)
        note_stderr(f"submitted {view['id']} (log: {view['log']})")
        return self.wait(view["id"])

    @classmethod
    def wait(cls, item_id: str, timeout: float | None = None, stream_log: bool = True) -> int:
        name, seq = QueueStore.parse_item_id(item_id)
        store = QueueStore(name)
        log_path = store.item_paths(seq)["log"]
        if store.read_item(seq) is None:
            raise QueueError(f"unknown work item {item_id!r}")

        deadline = time.time() + timeout if timeout else None
        offset = 0
        last_note: str | None = None

        while True:
            items = store.pruned_items()
            item = next((it for it in items if it["seq"] == seq), None) or store.read_item(seq)
            if item is None:
                raise QueueError(f"work item {item_id!r} disappeared")

            state = item.get("state")
            note: str | None = None
            if state == "queued":
                note = f"{item_id} queued at position {QueueStore.positions(items).get(seq)}"
            elif state == "running":
                note = f"{item_id} running"
            if note and note != last_note:
                note_stderr(note)
                last_note = note

            if stream_log:
                with contextlib.suppress(OSError):
                    with open(log_path, "rb") as fh:
                        fh.seek(offset)
                        chunk = fh.read()
                        if chunk:
                            sys.stdout.buffer.write(chunk)
                            sys.stdout.buffer.flush()
                            offset += len(chunk)

            if state in TERMINAL_STATES:
                code = cls.exit_code_for(item)
                note_stderr(f"{item_id} {state} exit={code}")
                return code
            if deadline is not None and time.time() >= deadline:
                note_stderr(f"{item_id} still {state}; wait limit reached, the item continues")
                return EXIT_WAIT_TIMEOUT
            time.sleep(POLL_INTERVAL_SEC)

    @classmethod
    def _collect_queues(
        cls, name: str | None, all_queues: bool, *, prune_first: bool, include_target: bool
    ) -> dict[str, Any]:
        root = QueueStore.queue_root()
        names = sorted(p.name for p in root.iterdir() if p.is_dir()) if (all_queues and root.is_dir()) else [name or TEST_QUEUE]

        queues: list[dict[str, Any]] = []
        for qname in names:
            store = QueueStore(qname)
            items = store.pruned_items() if prune_first else store.load_items()
            pos = QueueStore.positions(items)
            entry: dict[str, Any] = {
                "queue": qname,
                "items": [QueueStore.public_view(it, pos.get(it["seq"])) for it in items],
            }
            if include_target:
                entry["target"] = store.read_target_meta()
            queues.append(entry)
        return {"root": str(root), "queues": queues}

    @classmethod
    def status(cls, name: str | None, item_id: str | None, all_queues: bool) -> dict[str, Any]:
        """Return a pure read-only snapshot of queue items without reaping or mutating disk state."""
        if item_id:
            qname, seq = QueueStore.parse_item_id(item_id)
            items = QueueStore(qname).load_items()
            item = next((it for it in items if it["seq"] == seq), None)
            if item is None:
                raise QueueError(f"unknown work item {item_id!r}")
            return QueueStore.public_view(item, QueueStore.positions(items).get(seq))
        return cls._collect_queues(name, all_queues, prune_first=False, include_target=True)

    @classmethod
    def prune_queues(cls, name: str | None, all_queues: bool) -> dict[str, Any]:
        """Explicitly reap dead runners and purge expired terminal work-queue items."""
        return cls._collect_queues(name, all_queues, prune_first=True, include_target=False)

    @classmethod
    def cancel(cls, item_id: str) -> dict[str, Any]:
        name, seq = QueueStore.parse_item_id(item_id)
        store = QueueStore(name)
        with store.lock():
            item = next((it for it in store.prune(store.load_items()) if it["seq"] == seq), None)
            if item is None:
                raise QueueError(f"unknown work item {item_id!r}")
            if item.get("state") == "queued":
                item.update(state="cancelled", exit_code=EXIT_CANCELLED, finished_at=time.time())
                store.save_item(item)
            elif item.get("state") == "running" and item.get("runner_pid"):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(int(item["runner_pid"]), signal.SIGTERM)
        return QueueStore.public_view(item)

    @classmethod
    def ensure_queued(
        cls, label: str | None = None, timeout: float | None = None,
        *, argv: list[str] | None = None, script_path: str | None = None,
    ) -> None:
        """Re-run the current command through the `test` queue using explicit argv when provided, then exit."""
        if QueueStore.queue_disabled() or os.environ.get(ENV_ITEM) == TEST_QUEUE:
            return
        resolved_script = os.path.abspath(script_path if script_path is not None else sys.argv[0])
        resolved_argv = list(sys.argv[1:] if argv is None else argv)
        command = [sys.executable, resolved_script, *resolved_argv]
        sub = next((arg for arg in resolved_argv if not arg.startswith("-")), "")
        eff_label = label or f"{os.path.basename(resolved_script)} {sub}".strip()
        try:
            code = cls(TEST_QUEUE).run(command, cwd=os.getcwd(), timeout=timeout, label=eff_label)
        except QueueError as exc:
            note_stderr(str(exc))
            code = EXIT_USAGE
        sys.exit(code)

    @classmethod
    def _parse_runner_seq(cls, raw_seq: str) -> int | None:
        try:
            val = int(raw_seq)
        except ValueError:
            return None
        return val if val >= 1 else None

    @classmethod
    def main(cls, argv: list[str] | None = None) -> int:
        args = sys.argv[1:] if argv is None else argv
        if args[:1] == ["_runner"] and len(args) >= 3:
            seq = cls._parse_runner_seq(args[2])
            if seq is None:
                note_stderr(f"invalid runner sequence number: {args[2]!r}")
                return EXIT_USAGE
            return cls(args[1]).run_item(seq)
        return EXIT_USAGE


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

host_machine_id = QueueStore.host_machine_id
queue_root = QueueStore.queue_root
merge_queue_name = QueueStore.merge_queue_name
queue_kind = QueueStore.queue_kind
queue_disabled = QueueStore.queue_disabled
parse_item_id = QueueStore.parse_item_id
write_json_atomic = QueueStore.write_json_atomic
heartbeat_stale = QueueStore.heartbeat_stale
runner_alive = QueueStore.runner_alive
positions = QueueStore.positions
public_view = QueueStore.public_view
exit_code_for = WorkQueueRunner.exit_code_for
wait = WorkQueueRunner.wait
status = WorkQueueRunner.status
prune_queues = WorkQueueRunner.prune_queues
cancel = WorkQueueRunner.cancel
ensure_queued = WorkQueueRunner.ensure_queued


def queue_dir(name: str) -> Path:
    return QueueStore(name).queue_dir


def items_dir(name: str) -> Path:
    return QueueStore(name).items_dir


def item_paths(name: str, seq: int) -> dict[str, Path]:
    return QueueStore(name).item_paths(seq)


@contextlib.contextmanager
def queue_lock(name: str) -> Iterator[None]:
    """Short critical section for reading and changing a queue's items."""
    with QueueStore(name).lock():
        yield


def read_item(name: str, seq: int) -> dict[str, Any] | None:
    return QueueStore(name).read_item(seq)


def save_item(item: dict[str, Any]) -> None:
    QueueStore(str(item.get("queue") or "")).write_item(item)


def load_items(name: str) -> list[dict[str, Any]]:
    return QueueStore(name).load_items()


inspect_items = load_items


def prune(name: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return QueueStore(name).prune(items)


def submit(
    name: str, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None
) -> dict[str, Any]:
    return WorkQueueRunner(name).submit(command, cwd=cwd, timeout=timeout, label=label)


def run_item(name: str, seq: int) -> int:
    return WorkQueueRunner(name).run_item(seq)


def run(
    name: str, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None
) -> int:
    return WorkQueueRunner(name).run(command, cwd=cwd, timeout=timeout, label=label)


# ---------------------------------------------------------------------------
# CLI subcommand handler (`autorefine.py work-queue ...`)
# ---------------------------------------------------------------------------

import argparse as _argparse
import json as _json


def _cli_resolve_queue(args: _argparse.Namespace) -> str:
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


def _cli_split_command(argv: list[str]) -> tuple[list[str], list[str]]:
    if "--" in argv:
        idx = argv.index("--")
        return argv[:idx], argv[idx + 1 :]
    return argv, []


def cli_main(argv: list[str] | None = None) -> int:
    """Entrypoint for `autorefine.py work-queue ...`."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv[:1] == ["_runner"]:
        return WorkQueueRunner.main(raw_argv)
    own, command = _cli_split_command(raw_argv)

    parser = _argparse.ArgumentParser(
        prog="autorefine.py work-queue",
        description="auto-refine one-slot FIFO work queues (test and per-target merge).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_target(p: _argparse.ArgumentParser) -> None:
        p.add_argument(
            "--merge-target",
            nargs=2,
            metavar=("REPO", "BRANCH"),
            help="Use the merge queue of this repository and branch instead of the test queue.",
        )

    for cmd_name in ("submit", "run"):
        p = sub.add_parser(cmd_name)
        add_target(p)
        p.add_argument("--cwd", default=None)
        p.add_argument(
            "--timeout",
            type=float,
            default=None,
            help="Time limit for the command in seconds (0 disables). Default: 3600 test, 1800 merge.",
        )
        p.add_argument("--label", default=None)
    p = sub.add_parser("wait")
    p.add_argument("id")
    p.add_argument("--timeout", type=float, default=None, help="Stop waiting after this many seconds (exit 75).")
    p.add_argument("--no-log", action="store_true", help="Do not stream the item's output.")
    p = sub.add_parser("status")
    p.add_argument("id", nargs="?")
    add_target(p)
    p.add_argument("--all", action="store_true", help="Show every queue under the queue root.")
    p = sub.add_parser("prune", help="Reap dead runners and delete expired terminal items.")
    add_target(p)
    p.add_argument("--all", action="store_true", help="Prune every queue under the queue root.")
    p = sub.add_parser("cancel")
    p.add_argument("id")
    sub.add_parser("host-id", help="Print the canonical hardware host identifier as JSON without touching queues.")

    args = parser.parse_args(own)
    try:
        if args.cmd == "host-id":
            print(_json.dumps({"host_id": host_machine_id(), "platform": sys.platform}, indent=2))
            return 0
        if args.cmd == "submit":
            print(_json.dumps(submit(_cli_resolve_queue(args), command, args.cwd, args.timeout, args.label), indent=2))
            return 0
        if args.cmd == "run":
            return run(_cli_resolve_queue(args), command, args.cwd, args.timeout, args.label)
        if args.cmd == "wait":
            return wait(args.id, args.timeout, stream_log=not args.no_log)
        if args.cmd == "status":
            name = None if args.id else _cli_resolve_queue(args)
            print(_json.dumps(status(name, args.id, args.all), indent=2))
            return 0
        if args.cmd == "prune":
            print(_json.dumps(prune_queues(_cli_resolve_queue(args), args.all), indent=2))
            return 0
        if args.cmd == "cancel":
            print(_json.dumps(cancel(args.id), indent=2))
            return 0
    except QueueError as exc:
        note_stderr(str(exc))
        return EXIT_USAGE
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(WorkQueueRunner.main())
