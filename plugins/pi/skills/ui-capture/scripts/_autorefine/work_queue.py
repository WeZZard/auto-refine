"""Machine-local single-slot FIFO test and per-branch merge work queues (Layer 1).

Architecture:
- QueueDatabase: SQLite WAL transactional store (`queue.db`) with atomic monotonic
  sequence allocation, strict state constraints, and pure read-only inspection.
- WorkerLease: Kernel-managed non-blocking `flock(LOCK_EX | LOCK_NB)` on `worker.lock`
  (`O_CLOEXEC`) providing exact OS-level worker liveness with zero PID-reuse races.
- ProcessGroupWatchdog: PostgreSQL `postmaster_death_pipe`-style anonymous pipe EOF
  supervisor so external commands (and all descendants in their process group) are
  terminated immediately on cancel, timeout, or worker `SIGKILL`.
- QueueWorker: Single-writer on-demand daemon per queue with one `selectors` event loop
  handling UNIX Domain Socket control requests (`wake`, `cancel`), timeouts, and child
  completion sequentially with zero launch-vs-cancel or terminal-commit races.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import platform
import select
import selectors
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Iterator

TEST_QUEUE = "test"
DEFAULT_TIMEOUTS = {"test": 3600.0, "merge": 1800.0}
POLL_INTERVAL_SEC = 0.05
WAIT_POLL_INTERVAL_SEC = 0.05
RETENTION_SEC = 86400.0
TERM_GRACE_SEC = 10.0
WORKER_STARTUP_TIMEOUT_SEC = 5.0
TERMINAL_STATES = frozenset({"done", "timeout", "cancelled", "abandoned"})
EXIT_TIMEOUT, EXIT_CANCELLED, EXIT_ABANDONED, EXIT_WAIT_TIMEOUT, EXIT_USAGE = 124, 130, 69, 75, 2
ENV_ROOT, ENV_SWITCH, ENV_ITEM, ENV_ITEM_ID = (
    "AUTO_REFINE_QUEUE_ROOT", "AUTO_REFINE_QUEUE", "AUTO_REFINE_QUEUE_ITEM", "AUTO_REFINE_QUEUE_ITEM_ID",
)
_VIEW_FIELDS = (
    "id", "queue", "label", "state", "exit_code", "cwd", "command",
    "timeout_sec", "submitted_at", "started_at", "finished_at", "worker_pid", "submitter_pid", "log",
)
_STATE_EXIT_CODES = {"abandoned": EXIT_ABANDONED, "cancelled": EXIT_CANCELLED, "timeout": EXIT_TIMEOUT}

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS items (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    id               TEXT NOT NULL UNIQUE,
    queue            TEXT NOT NULL,
    label            TEXT NOT NULL,
    command_json     TEXT NOT NULL,
    cwd              TEXT NOT NULL,
    timeout_sec      REAL NOT NULL,
    state            TEXT NOT NULL CHECK (state IN ('queued','running','done','timeout','cancelled','abandoned')),
    exit_code        INTEGER,
    submitted_at     REAL NOT NULL,
    started_at       REAL,
    finished_at      REAL,
    submitter_pid    INTEGER,
    worker_pid       INTEGER,
    child_pgid       INTEGER,
    child_start_id   TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    log_path         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS queue_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class QueueError(Exception):
    """A usage or state error reported to the caller with exit code 2."""


# ---------------------------------------------------------------------------
# Pure OS / Process Helpers
# ---------------------------------------------------------------------------


def note_stderr(msg: str) -> None:
    print(f"[work-queue] {msg}", file=sys.stderr, flush=True)


def pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH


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


def _process_start_id(pid: int) -> str:
    """Return the OS process start timestamp token for `pid`, or `''` if unavailable."""
    if pid <= 0:
        return ""
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True, text=True, check=False, timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def _terminate_verified_pgid(pgid: int, expected_start_id: str, *, grace_sec: float = TERM_GRACE_SEC) -> None:
    """Terminate an orphaned process group only when its leader start timestamp matches (or leader already exited)."""
    if pgid <= 0 or not _pgid_alive(pgid):
        return
    if pid_alive(pgid):
        live_start = _process_start_id(pgid)
        if expected_start_id and live_start and live_start != expected_start_id:
            # PID was reused by an unrelated process; refuse to signal it.
            return
    _terminate_group(pgid, grace_sec)


def _terminate_group(pgid: int, grace_sec: float, *, child: subprocess.Popen[Any] | None = None) -> None:
    """Stop the whole group, reaping its leader when this process is its parent."""
    def alive() -> bool:
        return (child is not None and child.poll() is None) or _pgid_alive(pgid)

    for sig, delay in ((signal.SIGTERM, grace_sec), (signal.SIGKILL, 1.0)):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, sig)
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline and alive():
            time.sleep(0.02)
        if not alive():
            return


def _close_fd(fd_ref: list[int | None]) -> None:
    """Single-owner descriptor close helper preventing double-close of reused FDs."""
    fd = fd_ref[0]
    if fd is not None:
        fd_ref[0] = None
        with contextlib.suppress(OSError):
            os.close(fd)


# ---------------------------------------------------------------------------
# Kernel-Owned Worker Lease (`flock` with `O_CLOEXEC`)
# ---------------------------------------------------------------------------


class WorkerLease:
    """Exclusive OS-kernel `flock` lease owned strictly by one queue worker process."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fd: int | None = None

    def try_acquire(self) -> bool:
        """Attempt non-blocking acquisition of the exclusive worker lease."""
        if self._fd is not None:
            return True
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return True

    def release(self) -> None:
        """Release the exclusive worker lease."""
        fd = self._fd
        if fd is not None:
            self._fd = None
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    @classmethod
    def is_held(cls, lock_path: Path) -> bool:
        """Pure non-mutating check: return True iff a live worker currently holds `lock_path`."""
        if not lock_path.exists():
            return False
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(str(lock_path), flags)
        except OSError:
            return False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)


# ---------------------------------------------------------------------------
# SQLite WAL Transactional Queue Store
# ---------------------------------------------------------------------------


class QueueStore:
    """SQLite WAL transactional store, metadata, and paths for one work queue."""

    def __init__(self, queue_name: str = TEST_QUEUE) -> None:
        clean_name = str(queue_name or "").strip()
        if not clean_name:
            raise QueueError("queue_name must be a non-empty string")
        self.queue_name = clean_name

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
        """Return the deterministic queue name for one target repository and branch."""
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
        if not sep or not name or not seq.isdigit() or int(seq) < 1:
            raise QueueError(f"invalid work item ID {item_id!r}; expected <queue>.<seq>")
        return name, int(seq)

    @classmethod
    def positions(cls, items: list[dict[str, Any]]) -> dict[int, int]:
        """Return 0 for the running item and 1..N for queued items in submission order."""
        pos = {it["seq"]: 0 for it in items if it.get("state") == "running"}
        for rank, item in enumerate((it for it in items if it.get("state") == "queued"), start=1):
            pos[item["seq"]] = rank
        return pos

    @classmethod
    def public_view(cls, item: dict[str, Any], position: int | None = None) -> dict[str, Any]:
        view = {field: item.get(field) for field in _VIEW_FIELDS}
        view["runner_pid"] = item.get("worker_pid")
        if position is not None:
            view["position"] = position
        return view

    @property
    def queue_dir(self) -> Path:
        return self.queue_root() / self.queue_name

    @property
    def db_path(self) -> Path:
        return self.queue_dir / "queue.db"

    @property
    def logs_dir(self) -> Path:
        return self.queue_dir / "logs"

    @property
    def lock_path(self) -> Path:
        return self.queue_dir / "worker.lock"

    @property
    def worker_log_path(self) -> Path:
        return self.queue_dir / "worker.log"

    @property
    def socket_path(self) -> Path:
        """Short deterministic UNIX domain socket path safe under macOS's 104-byte SUN_LEN limit."""
        real_parent = os.path.realpath(str(self.queue_dir.parent)) if self.queue_dir.parent.exists() else str(self.queue_dir.parent)
        canonical = os.path.join(real_parent, self.queue_dir.name)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        return Path(f"/tmp/ar-wq-{os.getuid()}-{digest}.sock")

    def log_path_for(self, seq: int) -> Path:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise QueueError(f"Invalid item sequence number: {seq!r}")
        return self.logs_dir / f"{seq:08d}.log"

    @contextlib.contextmanager
    def _connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        if readonly:
            uri = f"file:{self.db_path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=10.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                yield conn
            finally:
                conn.close()
            return

        self.queue_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.executescript(_SCHEMA_SQL)
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _row_to_item(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "seq": int(row["seq"]),
            "queue": row["queue"],
            "label": row["label"],
            "command": json.loads(row["command_json"]),
            "cwd": row["cwd"],
            "timeout_sec": float(row["timeout_sec"]),
            "state": row["state"],
            "exit_code": row["exit_code"],
            "submitted_at": float(row["submitted_at"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "submitter_pid": row["submitter_pid"],
            "worker_pid": row["worker_pid"],
            "child_pgid": row["child_pgid"],
            "child_start_id": row["child_start_id"],
            "cancel_requested": bool(row["cancel_requested"]),
            "log": row["log_path"],
        }

    @contextlib.contextmanager
    def _tx(self) -> Any:
        """Run one `BEGIN IMMEDIATE` write transaction on SQLite WAL with automatic commit/rollback."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def set_target_meta(self, meta: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO queue_meta(key, value) VALUES ('target', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(meta),),
            )

    def read_target_meta(self) -> dict[str, Any] | None:
        if not self.db_path.is_file():
            return None
        try:
            with self._connect(readonly=True) as conn:
                row = conn.execute("SELECT value FROM queue_meta WHERE key='target'").fetchone()
                return json.loads(row["value"]) if row else None
        except (sqlite3.Error, ValueError):
            return None

    def enqueue(
        self, command: list[str], *, cwd: str, timeout_sec: float, label: str, submitter_pid: int
    ) -> dict[str, Any]:
        """Atomically allocate the next sequence number and insert a new `queued` work item."""
        now = time.time()
        with self._tx() as conn:
            placeholder_id = f"__pending__.{uuid.uuid4().hex}"
            cur = conn.execute(
                """
                INSERT INTO items (
                    id, queue, label, command_json, cwd, timeout_sec,
                    state, submitted_at, submitter_pid, log_path
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?, '')
                """,
                (placeholder_id, self.queue_name, label, json.dumps(list(command)), cwd, float(timeout_sec), now, submitter_pid),
            )
            seq = int(cur.lastrowid or 0)
            item_id = f"{self.queue_name}.{seq}"
            log_path = self.log_path_for(seq)
            log_path.touch()
            conn.execute("UPDATE items SET id=?, log_path=? WHERE seq=?", (item_id, str(log_path), seq))
            row = conn.execute("SELECT * FROM items WHERE seq=?", (seq,)).fetchone()
            assert row is not None
            return self._row_to_item(row)

    def load_items(self) -> list[dict[str, Any]]:
        """Pure read-only snapshot of all items in this queue ordered by `seq`."""
        if not self.db_path.is_file():
            return []
        try:
            with self._connect(readonly=True) as conn:
                rows = conn.execute("SELECT * FROM items WHERE queue=? ORDER BY seq ASC", (self.queue_name,)).fetchall()
                return [self._row_to_item(r) for r in rows]
        except sqlite3.Error:
            return []

    def read_item(self, seq: int) -> dict[str, Any] | None:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1 or not self.db_path.is_file():
            return None
        try:
            with self._connect(readonly=True) as conn:
                row = conn.execute(
                    "SELECT * FROM items WHERE queue=? AND seq=?", (self.queue_name, seq)
                ).fetchone()
                return self._row_to_item(row) if row else None
        except sqlite3.Error:
            return None

    def claim_next_queued(self, worker_pid: int) -> dict[str, Any] | None:
        """Atomically claim the head `queued` item (skipping pre-cancelled items) and mark it `running`."""
        now = time.time()
        with self._tx() as conn:
            while True:
                row = conn.execute(
                    "SELECT * FROM items WHERE queue=? AND state='queued' ORDER BY seq ASC LIMIT 1",
                    (self.queue_name,),
                ).fetchone()
                if row is None:
                    return None
                if row["cancel_requested"]:
                    conn.execute(
                        "UPDATE items SET state='cancelled', exit_code=?, finished_at=? WHERE seq=?",
                        (EXIT_CANCELLED, now, row["seq"]),
                    )
                    continue
                conn.execute(
                    "UPDATE items SET state='running', started_at=?, worker_pid=? WHERE seq=?",
                    (now, worker_pid, row["seq"]),
                )
                updated = conn.execute("SELECT * FROM items WHERE seq=?", (row["seq"],)).fetchone()
                assert updated is not None
                return self._row_to_item(updated)

    def record_child_pgid(self, seq: int, pgid: int, start_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE items SET child_pgid=?, child_start_id=? WHERE queue=? AND seq=?",
                (pgid, start_id, self.queue_name, seq),
            )

    def commit_terminal(self, seq: int, *, state: str, exit_code: int) -> dict[str, Any] | None:
        """Atomically transition an active item to a terminal state, honoring `cancel_requested`."""
        now = time.time()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM items WHERE queue=? AND seq=?", (self.queue_name, seq)
            ).fetchone()
            if row is None:
                return None
            if row["state"] in TERMINAL_STATES:
                return self._row_to_item(row)
            eff_state = state
            eff_code = exit_code
            if row["cancel_requested"] and eff_state != "abandoned":
                eff_state = "cancelled"
                eff_code = EXIT_CANCELLED
            conn.execute(
                "UPDATE items SET state=?, exit_code=?, finished_at=? WHERE queue=? AND seq=?",
                (eff_state, eff_code, now, self.queue_name, seq),
            )
            updated = conn.execute("SELECT * FROM items WHERE seq=?", (seq,)).fetchone()
            return self._row_to_item(updated) if updated else None

    def request_cancel(self, seq: int) -> dict[str, Any]:
        """Atomically cancel a `queued` item or set `cancel_requested=1` on a `running` item."""
        now = time.time()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM items WHERE queue=? AND seq=?", (self.queue_name, seq)
            ).fetchone()
            if row is None:
                raise QueueError(f"unknown work item '{self.queue_name}.{seq}'")
            if row["state"] == "queued":
                conn.execute(
                    "UPDATE items SET state='cancelled', exit_code=?, cancel_requested=1, finished_at=? WHERE seq=?",
                    (EXIT_CANCELLED, now, seq),
                )
            elif row["state"] == "running":
                conn.execute("UPDATE items SET cancel_requested=1 WHERE seq=?", (seq,))
            updated = conn.execute("SELECT * FROM items WHERE seq=?", (seq,)).fetchone()
            assert updated is not None
            return self._row_to_item(updated)

    def recover_stranded_running(self) -> list[dict[str, Any]]:
        """Reap any `running` items left behind by a crashed worker (caller MUST hold `WorkerLease`)."""
        if not self.db_path.is_file():
            return []
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM items WHERE queue=? AND state='running' ORDER BY seq ASC",
                (self.queue_name,),
            ).fetchall()
            stranded = [self._row_to_item(r) for r in rows]

        # Reap verified orphaned process groups BEFORE marking abandoned (reap-before-admit).
        for item in stranded:
            pgid = item.get("child_pgid")
            start_id = str(item.get("child_start_id") or "")
            if isinstance(pgid, int) and pgid > 0:
                _terminate_verified_pgid(pgid, start_id)

        if not stranded:
            return []

        now = time.time()
        recovered: list[dict[str, Any]] = []
        with self._tx() as conn:
            for item in stranded:
                conn.execute(
                    "UPDATE items SET state='abandoned', exit_code=?, finished_at=? WHERE queue=? AND seq=? AND state='running'",
                    (EXIT_ABANDONED, now, self.queue_name, item["seq"]),
                )
                row = conn.execute("SELECT * FROM items WHERE seq=?", (item["seq"],)).fetchone()
                if row is not None:
                    recovered.append(self._row_to_item(row))
        return recovered

    def purge_expired(self, *, retention_sec: float = RETENTION_SEC) -> int:
        """Delete terminal items whose `finished_at` is older than `retention_sec`, removing their log files."""
        if not self.db_path.is_file():
            return 0
        cutoff = time.time() - retention_sec
        removed_logs: list[str] = []
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT seq, log_path FROM items WHERE queue=? AND state IN ('done','timeout','cancelled','abandoned') "
                "AND finished_at IS NOT NULL AND finished_at < ?",
                (self.queue_name, cutoff),
            ).fetchall()
            for row in rows:
                removed_logs.append(str(row["log_path"]))
                conn.execute("DELETE FROM items WHERE seq=?", (row["seq"],))
        for lp in removed_logs:
            if lp:
                with contextlib.suppress(OSError):
                    os.unlink(lp)
        return len(removed_logs)

    def has_queued_items(self) -> bool:
        if not self.db_path.is_file():
            return False
        try:
            with self._connect(readonly=True) as conn:
                row = conn.execute(
                    "SELECT 1 FROM items WHERE queue=? AND state='queued' LIMIT 1", (self.queue_name,)
                ).fetchone()
                return row is not None
        except sqlite3.Error:
            return False


# ---------------------------------------------------------------------------
# Single-Writer Queue Worker (`selectors` + UNIX Socket + Pipe Watchdog)
# ---------------------------------------------------------------------------


class ProcessGroupWatchdog:
    """Run separately so closing the worker pipe also stops orphaned descendants."""

    def __init__(self, death_fd: int, report_fd: int, grace_sec: float) -> None:
        self.death_fd = death_fd
        self.report_fd = report_fd
        self.grace_sec = grace_sec

    @staticmethod
    def _ignore_signal(_signum: int, _frame: Any) -> None:
        # A Python handler resets to the default on exec. SIG_IGN would also affect the command.
        pass

    def _report_group(self, pgid: int) -> None:
        with contextlib.suppress(OSError):
            os.write(self.report_fd, f"{pgid}\n".encode("ascii"))
        os.close(self.report_fd)

    def _cancel_requested(self) -> bool:
        try:
            readable, _, _ = select.select([self.death_fd], [], [], 0.02)
            if not readable:
                return False
            data = os.read(self.death_fd, 16)
            return not data or b"T" in data
        except (OSError, ValueError):
            return True

    def run(self, command: list[str]) -> int:
        signal.signal(signal.SIGTERM, self._ignore_signal)
        signal.signal(signal.SIGINT, self._ignore_signal)
        try:
            try:
                child = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
            except OSError as exc:
                note_stderr(f"failed to start command: {exc}")
                self._report_group(0)
                return 127

            self._report_group(child.pid)
            while child.poll() is None or _pgid_alive(child.pid):
                if self._cancel_requested():
                    _terminate_group(child.pid, self.grace_sec, child=child)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        child.wait(timeout=0.5)
                    return EXIT_CANCELLED
            return child.returncode
        finally:
            os.close(self.death_fd)


class QueueWorker:
    """Single-writer per-queue worker that owns execution, cancellation, and crash recovery."""

    def __init__(self, queue_name: str = TEST_QUEUE) -> None:
        self.queue_name = queue_name
        self.store = QueueStore(queue_name)
        self.lease = WorkerLease(self.store.lock_path)
        self._shutdown_requested = False

    def _bind_control_socket(self) -> socket.socket:
        sock_path = self.store.socket_path
        with contextlib.suppress(OSError):
            sock_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.setblocking(False)
        old_umask = os.umask(0o077)
        try:
            srv.bind(str(sock_path))
        finally:
            os.umask(old_umask)
        srv.listen(32)
        return srv

    def _close_control_socket(self, srv: socket.socket | None) -> None:
        if srv is not None:
            with contextlib.suppress(OSError):
                srv.close()
        with contextlib.suppress(OSError):
            self.store.socket_path.unlink()

    def _handle_control_connection(
        self, srv: socket.socket, active_seq: int | None, on_cancel_active: Any
    ) -> None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(1.0)
            try:
                raw = b""
                while b"\n" not in raw and len(raw) < 4096:
                    chunk = conn.recv(1024)
                    if not chunk:
                        break
                    raw += chunk
                req = json.loads(raw.decode("utf-8").strip() or "{}")
            except (OSError, ValueError):
                return
            op = req.get("op")
            resp: dict[str, Any]
            if op == "wake":
                resp = {"ok": True}
            elif op == "cancel":
                seq = req.get("seq")
                if isinstance(seq, int) and seq >= 1:
                    try:
                        updated = self.store.request_cancel(seq)
                        if active_seq == seq and updated.get("state") == "running":
                            on_cancel_active()
                        resp = {"ok": True, "item": updated}
                    except QueueError as exc:
                        resp = {"ok": False, "error": str(exc)}
                else:
                    resp = {"ok": False, "error": "invalid seq"}
            else:
                resp = {"ok": False, "error": f"unknown op: {op!r}"}
            with contextlib.suppress(OSError):
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def _execute_item(
        self, item: dict[str, Any], srv: socket.socket, watchdog_source: BinaryIO
    ) -> tuple[str, int]:
        """Run one claimed item under the pipe-EOF process-group watchdog inside the single event loop."""
        seq = int(item["seq"])
        timeout = float(item.get("timeout_sec") or 0.0)
        log_path = Path(item["log"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, ENV_ITEM: self.queue_name, ENV_ITEM_ID: item["id"]}

        death_r_raw, death_w_raw = os.pipe()
        report_r_raw, report_w_raw = os.pipe()
        death_r: list[int | None] = [death_r_raw]
        death_w: list[int | None] = [death_w_raw]
        report_r: list[int | None] = [report_r_raw]
        report_w: list[int | None] = [report_w_raw]

        os.set_inheritable(death_r_raw, True)
        os.set_inheritable(report_w_raw, True)

        cancelled = False
        timed_out = False
        watchdog: subprocess.Popen[Any] | None = None

        def _trigger_cancel() -> None:
            nonlocal cancelled
            cancelled = True
            _close_fd(death_w)

        try:
            with open(log_path, "ab") as log_fh:
                try:
                    watchdog_source.seek(0)
                    watchdog = subprocess.Popen(
                        [
                            sys.executable, "-I", "-", "_watchdog",
                            str(death_r_raw), str(report_w_raw), str(TERM_GRACE_SEC),
                            *item["command"],
                        ],
                        cwd=item["cwd"],
                        env=env,
                        stdin=watchdog_source,
                        stdout=log_fh,
                        stderr=subprocess.STDOUT,
                        pass_fds=(death_r_raw, report_w_raw),
                    )
                except OSError as exc:
                    log_fh.write(f"[work-queue] failed to start command: {exc}\n".encode("utf-8"))
                    log_fh.flush()
                    return ("done", 127)
                finally:
                    _close_fd(death_r)
                    _close_fd(report_w)

                # Read child_pgid from watchdog (short bounded read).
                pgid_buf = b""
                read_deadline = time.monotonic() + 5.0
                while b"\n" not in pgid_buf and time.monotonic() < read_deadline:
                    r_ready, _, _ = select.select([report_r_raw], [], [], 0.05)
                    if r_ready:
                        chunk = os.read(report_r_raw, 64)
                        if not chunk:
                            break
                        pgid_buf += chunk
                    elif watchdog.poll() is not None:
                        break
                _close_fd(report_r)

                pgid_str = pgid_buf.decode("ascii", errors="ignore").strip()
                if pgid_str.isdigit() and int(pgid_str) > 0:
                    pgid_val = int(pgid_str)
                    self.store.record_child_pgid(seq, pgid_val, _process_start_id(pgid_val))

                deadline = time.monotonic() + timeout if timeout > 0 else None
                sel = selectors.DefaultSelector()
                sel.register(srv, selectors.EVENT_READ)
                try:
                    while True:
                        # Check if a cancellation request arrived right before/during spawn.
                        if not cancelled:
                            if self._shutdown_requested:
                                _trigger_cancel()
                            else:
                                cur = self.store.read_item(seq)
                                if cur is not None and cur.get("cancel_requested"):
                                    _trigger_cancel()

                        rc = watchdog.poll()
                        if rc is not None:
                            if cancelled:
                                return ("cancelled", EXIT_CANCELLED)
                            if timed_out:
                                return ("timeout", EXIT_TIMEOUT)
                            return ("done", int(rc))

                        if not cancelled and not timed_out and deadline is not None and time.monotonic() >= deadline:
                            timed_out = True
                            log_fh.write(f"\n[work-queue] time limit of {timeout:g}s reached; terminating\n".encode("utf-8"))
                            log_fh.flush()
                            _close_fd(death_w)

                        events = sel.select(timeout=POLL_INTERVAL_SEC)
                        for _key, _mask in events:
                            self._handle_control_connection(srv, seq, _trigger_cancel)
                finally:
                    sel.close()
        except BaseException:
            _close_fd(death_w)
            if watchdog is not None and watchdog.poll() is None:
                with contextlib.suppress(subprocess.TimeoutExpired):
                    watchdog.wait(timeout=TERM_GRACE_SEC + 2.0)
            raise
        finally:
            _close_fd(death_r)
            _close_fd(death_w)
            _close_fd(report_r)
            _close_fd(report_w)

    def serve(self) -> int:
        """Acquire exclusive worker lease, recover any stranded items, and drain the queue until empty."""
        # Keep this module open while draining the single-slot queue. A plugin update
        # can replace its directory between jobs. Each watchdog reads the same file.
        with open(__file__, "rb", buffering=0) as watchdog_source:
            return self._drain(watchdog_source)

    def _drain(self, watchdog_source: BinaryIO) -> int:
        if not self.lease.try_acquire():
            return 0

        def _on_signal(_signum: int, _frame: Any) -> None:
            self._shutdown_requested = True

        prev_term = signal.signal(signal.SIGTERM, _on_signal)
        prev_int = signal.signal(signal.SIGINT, _on_signal)
        srv: socket.socket | None = None
        try:
            self.store.recover_stranded_running()
            self.store.purge_expired()
            srv = self._bind_control_socket()

            while not self._shutdown_requested:
                item = self.store.claim_next_queued(os.getpid())
                if item is None:
                    # Close control socket BEFORE re-checking SQLite so no concurrent submitter can
                    # receive a `wake` ACK from a worker that is about to exit.
                    self._close_control_socket(srv)
                    srv = None
                    if self.store.has_queued_items() and not self._shutdown_requested:
                        srv = self._bind_control_socket()
                        continue
                    break

                seq = int(item["seq"])
                committed = False
                try:
                    state, code = self._execute_item(item, srv, watchdog_source)
                    self.store.commit_terminal(seq, state=state, exit_code=code)
                    committed = True
                finally:
                    if not committed:
                        with contextlib.suppress(Exception):
                            self.store.commit_terminal(seq, state="abandoned", exit_code=EXIT_ABANDONED)
            return 0
        finally:
            self._close_control_socket(srv)
            self.lease.release()
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGINT, prev_int)


# ---------------------------------------------------------------------------
# Client Facade (`WorkQueueRunner`)
# ---------------------------------------------------------------------------


class WorkQueueRunner:
    """Submits, waits on, cancels, prunes, and inspects single-slot FIFO work queues."""

    def __init__(self, queue_name: str = TEST_QUEUE) -> None:
        self.queue_name = queue_name
        self.store = QueueStore(queue_name)

    @classmethod
    def exit_code_for(cls, item: dict[str, Any]) -> int:
        mapped = _STATE_EXIT_CODES.get(item.get("state") or "")
        if mapped is not None:
            return mapped
        return int(item["exit_code"]) if item.get("exit_code") is not None else 1

    def _send_control(self, payload: dict[str, Any], *, timeout: float = 1.0) -> dict[str, Any] | None:
        sock_path = self.store.socket_path
        if not sock_path.exists():
            return None
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(sock_path))
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            raw = b""
            while b"\n" not in raw and len(raw) < 65536:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                raw += chunk
            return json.loads(raw.decode("utf-8").strip()) if raw.strip() else None
        except (OSError, ValueError):
            return None
        finally:
            sock.close()

    def _spawn_worker_process(self) -> None:
        # Only the client needs this import. The watchdog runs this module in isolation.
        from _autorefine.primitives import start_background_process

        cli_entry = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "autorefine.py"))
        cmd = (
            [sys.executable, cli_entry, "work-queue", "_worker", self.queue_name]
            if os.path.isfile(cli_entry)
            else [sys.executable, os.path.abspath(__file__), "_worker", self.queue_name]
        )
        self.store.queue_dir.mkdir(parents=True, exist_ok=True)
        start_background_process(cmd, self.store.worker_log_path)

    def ensure_worker(self, *, timeout: float = WORKER_STARTUP_TIMEOUT_SEC) -> None:
        """Ensure the queue's single worker process is awake and draining queued items."""
        deadline = time.monotonic() + timeout
        spawned = False
        while time.monotonic() < deadline:
            resp = self._send_control({"op": "wake"}, timeout=0.35)
            if resp and resp.get("ok"):
                return
            if not WorkerLease.is_held(self.store.lock_path):
                if not self.store.has_queued_items():
                    return
                if not spawned:
                    self._spawn_worker_process()
                    spawned = True
            time.sleep(0.03)
        if not spawned and self.store.has_queued_items():
            self._spawn_worker_process()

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
        item = self.store.enqueue(
            command,
            cwd=os.path.abspath(cwd or os.getcwd()),
            timeout_sec=eff_timeout,
            label=label or os.path.basename(command[0]),
            submitter_pid=os.getpid(),
        )
        self.ensure_worker()
        items = self.store.load_items()
        pos = QueueStore.positions(items).get(item["seq"])
        return QueueStore.public_view(item, pos)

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
        runner = cls(name)
        store = runner.store
        initial = store.read_item(seq)
        if initial is None:
            raise QueueError(f"unknown work item {item_id!r}")
        log_path = Path(initial["log"])

        deadline = time.time() + timeout if timeout else None
        offset = 0
        last_note: str | None = None

        def _drain_log() -> None:
            nonlocal offset
            if not stream_log:
                return
            with contextlib.suppress(OSError):
                with open(log_path, "rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
                    if chunk:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                        offset += len(chunk)

        while True:
            items = store.load_items()
            item = next((it for it in items if it["seq"] == seq), None) or store.read_item(seq)
            if item is None:
                raise QueueError(f"work item {item_id!r} disappeared")

            state = item.get("state")
            if state in ("queued", "running") and not WorkerLease.is_held(store.lock_path):
                # Worker exited or crashed: wake a fresh worker to recover stranded state and resume.
                if state == "running":
                    lease = WorkerLease(store.lock_path)
                    if lease.try_acquire():
                        try:
                            store.recover_stranded_running()
                        finally:
                            lease.release()
                if store.has_queued_items():
                    runner.ensure_worker()
                items = store.load_items()
                item = next((it for it in items if it["seq"] == seq), None) or item
                state = item.get("state")

            note: str | None = None
            if state == "queued":
                note = f"{item_id} queued at position {QueueStore.positions(items).get(seq)}"
            elif state == "running":
                note = f"{item_id} running"
            if note and note != last_note:
                note_stderr(note)
                last_note = note

            _drain_log()

            if state in TERMINAL_STATES:
                code = cls.exit_code_for(item)
                note_stderr(f"{item_id} {state} exit={code}")
                return code
            if deadline is not None and time.time() >= deadline:
                note_stderr(f"{item_id} still {state}; wait limit reached, the item continues")
                return EXIT_WAIT_TIMEOUT
            time.sleep(WAIT_POLL_INTERVAL_SEC)

    @classmethod
    def _discover_queue_names(cls, name: str | None, all_queues: bool) -> list[str]:
        root = QueueStore.queue_root()
        if all_queues and root.is_dir():
            return sorted(p.name for p in root.iterdir() if p.is_dir() and (p / "queue.db").is_file())
        return [name or TEST_QUEUE]

    @classmethod
    def status(cls, name: str | None, item_id: str | None, all_queues: bool) -> dict[str, Any]:
        """Pure read-only snapshot of queue items without mutating disk state."""
        if item_id:
            qname, seq = QueueStore.parse_item_id(item_id)
            items = QueueStore(qname).load_items()
            item = next((it for it in items if it["seq"] == seq), None)
            if item is None:
                raise QueueError(f"unknown work item {item_id!r}")
            return QueueStore.public_view(item, QueueStore.positions(items).get(seq))

        root = QueueStore.queue_root()
        queues: list[dict[str, Any]] = []
        for qname in cls._discover_queue_names(name, all_queues):
            store = QueueStore(qname)
            items = store.load_items()
            pos = QueueStore.positions(items)
            queues.append({
                "queue": qname,
                "worker_alive": WorkerLease.is_held(store.lock_path),
                "items": [QueueStore.public_view(it, pos.get(it["seq"])) for it in items],
                "target": store.read_target_meta(),
            })
        return {"root": str(root), "queues": queues}

    @classmethod
    def prune_queues(cls, name: str | None, all_queues: bool) -> dict[str, Any]:
        """Explicitly recover stranded items (when no worker holds the lease) and purge expired terminal items."""
        root = QueueStore.queue_root()
        queues: list[dict[str, Any]] = []
        for qname in cls._discover_queue_names(name, all_queues):
            store = QueueStore(qname)
            if store.db_path.is_file():
                lease = WorkerLease(store.lock_path)
                if lease.try_acquire():
                    try:
                        store.recover_stranded_running()
                    finally:
                        lease.release()
                store.purge_expired()
            items = store.load_items()
            pos = QueueStore.positions(items)
            queues.append({
                "queue": qname,
                "worker_alive": WorkerLease.is_held(store.lock_path),
                "items": [QueueStore.public_view(it, pos.get(it["seq"])) for it in items],
            })
        return {"root": str(root), "queues": queues}

    @classmethod
    def cancel(cls, item_id: str) -> dict[str, Any]:
        """Cancel a queued or running item via the worker control socket (or directly in SQLite)."""
        name, seq = QueueStore.parse_item_id(item_id)
        runner = cls(name)
        resp = runner._send_control({"op": "cancel", "seq": seq}, timeout=1.0)
        if resp and resp.get("ok") and isinstance(resp.get("item"), dict):
            return QueueStore.public_view(resp["item"])
        if resp and not resp.get("ok") and resp.get("error"):
            raise QueueError(str(resp["error"]))

        updated = runner.store.request_cancel(seq)
        # If the item was running and no worker holds the lease, recover it immediately.
        if updated.get("state") == "running":
            lease = WorkerLease(runner.store.lock_path)
            if lease.try_acquire():
                try:
                    runner.store.recover_stranded_running()
                finally:
                    lease.release()
            else:
                # Worker is alive and may have just opened its socket; notify once more.
                runner._send_control({"op": "cancel", "seq": seq}, timeout=0.5)
            refreshed = runner.store.read_item(seq)
            if refreshed is not None:
                updated = refreshed
        return QueueStore.public_view(updated)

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
    def main(cls, argv: list[str] | None = None) -> int:
        args = sys.argv[1:] if argv is None else argv
        if args[:1] == ["_watchdog"] and len(args) >= 5:
            return ProcessGroupWatchdog(int(args[1]), int(args[2]), float(args[3])).run(args[4:])
        if args[:1] == ["_worker"] and len(args) == 2 and args[1].strip():
            return QueueWorker(args[1].strip()).serve()
        note_stderr(f"invalid internal work-queue arguments: {args!r}")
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


def submit(
    name: str, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None
) -> dict[str, Any]:
    return WorkQueueRunner(name).submit(command, cwd=cwd, timeout=timeout, label=label)


def run(
    name: str, command: list[str], cwd: str | None = None, timeout: float | None = None, label: str | None = None
) -> int:
    return WorkQueueRunner(name).run(command, cwd=cwd, timeout=timeout, label=label)


# ---------------------------------------------------------------------------
# CLI subcommand handler (`autorefine.py work-queue ...`)
# ---------------------------------------------------------------------------


def _cli_resolve_queue(args: argparse.Namespace) -> str:
    target = getattr(args, "merge_target", None)
    if not target:
        return TEST_QUEUE
    repo, branch = target
    name = merge_queue_name(repo, branch)
    store = QueueStore(name)
    if store.read_target_meta() is None:
        store.set_target_meta({"kind": "merge", "repo": os.path.realpath(repo), "branch": branch})
    return name


def _cli_split_command(argv: list[str]) -> tuple[list[str], list[str]]:
    if "--" in argv:
        idx = argv.index("--")
        return argv[:idx], argv[idx + 1 :]
    return argv, []


def cli_main(argv: list[str] | None = None) -> int:
    """Entrypoint for `autorefine.py work-queue ...`."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv[:1] in (["_worker"], ["_runner"]):
        return WorkQueueRunner.main(raw_argv)
    from _autorefine.primitives import add_command

    own, command = _cli_split_command(raw_argv)

    parser = argparse.ArgumentParser(
        prog="autorefine.py work-queue",
        description="Serialize local tests or merges in submission order. Each repository and target branch "
                    "has its own merge queue. Queues live under ~/Library/Application Support/AutoRefine/queues "
                    "on macOS or $XDG_STATE_HOME/auto-refine/queues on Linux (default state home: ~/.local/state). "
                    f"Set {ENV_ROOT} to override the queue directory.",
        epilog="Run a subcommand with --help for examples. Queue usage errors exit 2.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add_target(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--merge-target",
            nargs=2,
            metavar=("REPO", "BRANCH"),
            help="Use the merge queue of this repository and branch instead of the test queue.",
        )

    results = (
        f"Returns the command's exit code, {EXIT_TIMEOUT} on execution timeout, "
        f"{EXIT_CANCELLED} on cancellation or {EXIT_ABANDONED} if the worker abandoned the item."
    )
    item_help = "Use the id from submit, such as test.1."
    command_usage = "%(prog)s [options] -- <command> [args ...]"
    submit_parser = add_command(
        sub, "submit", "Enqueue a command and immediately print its JSON record.",
        "Pass the returned id to wait, status or cancel. Submitting inside the same queue exits 2. "
        "Use run for nested work.",
        usage=command_usage, example='--label "full tests" -- python3 -m unittest discover',
    )
    run_parser = add_command(
        sub, "run", "Enqueue a command and stream its output until it finishes.",
        f"Nested work in the same queue runs inline. {results}",
        usage=command_usage, example='--merge-target "$repo" "$branch" -- git -C "$repo" merge --ff-only "$session_branch"',
    )
    for p in (submit_parser, run_parser):
        add_target(p)
        p.add_argument("--cwd", default=None, help="Run in this directory. Defaults to the current directory.")
        p.add_argument(
            "--timeout",
            type=float,
            default=None,
            help=f"Limit execution to this many seconds. Defaults to {DEFAULT_TIMEOUTS['test']:g} for tests "
                 f"and {DEFAULT_TIMEOUTS['merge']:g} for merges. Use 0 to disable the limit.",
        )
        p.add_argument("--label", default=None, help="Name the item in status output. Defaults to the executable name.")
    p = add_command(
        sub, "wait", "Stream the item log and wait for completion.",
        f"{results} Exit {EXIT_WAIT_TIMEOUT} leaves the item queued or running. Repeat wait with the same id to check again.",
        example="test.1 --timeout 60",
    )
    p.add_argument("id", help=item_help)
    p.add_argument("--timeout", type=float, default=None, help="Limit this wait in seconds. Zero or omission waits indefinitely.")
    p.add_argument("--no-log", action="store_true", help="Suppress the item's output.")
    p = add_command(
        sub, "status", "Print one item or a queue snapshot as JSON.",
        "The default queue is test. Position 0 means running and 1 means next in line.",
        example="--all",
    )
    p.add_argument("id", nargs="?", help=f"{item_help} This overrides queue selection.")
    add_target(p)
    p.add_argument("--all", action="store_true", help="Show every queue under the queue root.")
    p = add_command(
        sub, "prune", "Recover stranded work and delete expired items and their logs.",
        f"Recover running items only when no worker holds the lease. Remove completed items older than "
        f"{RETENTION_SEC / 3600:g} hours and print the remaining queues as JSON. Defaults to the test queue.",
        example="",
    )
    add_target(p)
    p.add_argument("--all", action="store_true", help="Prune every queue under the queue root.")
    p = add_command(
        sub, "cancel", "Request cancellation of a queued or running command.",
        f"Print the updated item as JSON. Use wait to confirm termination. Cancelled items exit {EXIT_CANCELLED}.",
        example="test.1",
    )
    p.add_argument("id", help=item_help)
    add_command(
        sub, "host-id", "Print the host identifier and platform as JSON without touching queues.",
        "Compare host_id on the controller and worker before offloading tests.",
        example="",
    )

    args = parser.parse_args(own)
    try:
        if args.cmd == "host-id":
            print(json.dumps({"host_id": host_machine_id(), "platform": sys.platform}, indent=2))
            return 0
        if args.cmd == "submit":
            print(json.dumps(submit(_cli_resolve_queue(args), command, args.cwd, args.timeout, args.label), indent=2))
            return 0
        if args.cmd == "run":
            return run(_cli_resolve_queue(args), command, args.cwd, args.timeout, args.label)
        if args.cmd == "wait":
            return wait(args.id, args.timeout, stream_log=not args.no_log)
        if args.cmd == "status":
            name = None if args.id else _cli_resolve_queue(args)
            print(json.dumps(status(name, args.id, args.all), indent=2))
            return 0
        if args.cmd == "prune":
            print(json.dumps(prune_queues(_cli_resolve_queue(args), args.all), indent=2))
            return 0
        if args.cmd == "cancel":
            print(json.dumps(cancel(args.id), indent=2))
            return 0
    except QueueError as exc:
        note_stderr(str(exc))
        return EXIT_USAGE
    return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(WorkQueueRunner.main())
