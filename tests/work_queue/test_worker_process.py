"""Process-level boundary tests for WorkQueue FIFO execution, cancellation, timeouts, and SIGKILL recovery."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
import unittest
import warnings
from unittest import mock

from _autorefine import work_queue
from _autorefine.work_queue import (
    ENV_ROOT,
    EXIT_ABANDONED,
    EXIT_CANCELLED,
    EXIT_TIMEOUT,
    TEST_QUEUE,
    QueueStore,
    QueueWorker,
    WorkQueueRunner,
    cancel,
    pid_alive,
    status,
    submit,
    wait,
)
from tests.support.files import make_temp_dir, read_text, write_text
from tests.support.paths import SCRIPTS_DIR


def _wait_for_file(path: str, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                content = fh.read().strip()
            if content:
                return content
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for file {path}")


class WorkQueueProcessBoundaryTests(unittest.TestCase):
    def test_submit_returns_before_job_finishes_and_reaps_worker_without_warnings(self) -> None:
        tmp = make_temp_dir(self)
        with (
            mock.patch.dict(os.environ, {ENV_ROOT: os.path.join(tmp, "queues")}),
            warnings.catch_warnings(record=True, action="always", category=ResourceWarning) as caught,
        ):
            # The job can only finish successfully once submit has returned.
            command = "import os, time\nwhile not os.path.exists('release'): time.sleep(0.02)"
            item = submit(TEST_QUEUE, [sys.executable, "-c", command], cwd=tmp, timeout=5.0)
            write_text(os.path.join(tmp, "release"), "ok")
            self.assertEqual(wait(item["id"], timeout=10.0, stream_log=False), 0)

            # The worker exits after publishing the result. Don't launch another process to reap it.
            worker_pid = status(None, item["id"], False)["worker_pid"]
            deadline = time.monotonic() + 3.0
            while pid_alive(worker_pid) and time.monotonic() < deadline:
                time.sleep(0.02)

        with self.subTest("worker warnings"):
            self.assertEqual([str(w.message) for w in caught if w.category is ResourceWarning], [])
        with self.assertRaises(ChildProcessError, msg=f"Worker {worker_pid} was not reaped"):
            os.waitpid(worker_pid, os.WNOHANG)

    def test_worker_runs_waiting_job_after_plugin_directory_moves(self) -> None:
        tmp = make_temp_dir(self)
        plugin = os.path.join(tmp, "plugin")
        shutil.copytree(SCRIPTS_DIR, plugin, ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
        project = os.path.join(tmp, "project")
        os.mkdir(project)

        with mock.patch.dict(os.environ, {ENV_ROOT: os.path.join(tmp, "queues")}):
            # Queue both jobs before starting the worker so the move happens between launches.
            store = QueueStore(TEST_QUEUE)
            first = store.enqueue(
                [sys.executable, "-c", "import os; os.rename('plugin', 'retired')"],
                cwd=tmp, timeout_sec=5.0, label="move plugin", submitter_pid=os.getpid(),
            )
            second = store.enqueue(
                [sys.executable, "-c", "import os; print(os.getcwd()); raise SystemExit(17)"],
                cwd=project, timeout_sec=5.0, label="report cwd", submitter_pid=os.getpid(),
            )
            subprocess.run(
                [sys.executable, os.path.join(plugin, "autorefine.py"), "work-queue", "_worker", TEST_QUEUE],
                cwd=tmp, check=True, timeout=10.0,
            )

            self.assertEqual(status(None, first["id"], False)["exit_code"], 0)
            result = status(None, second["id"], False)
            self.assertEqual((result["state"], result["exit_code"]), ("done", 17))
            self.assertEqual(read_text(result["log"]).strip(), os.path.realpath(project))

    def test_fifo_slot_waits_for_background_descendants_before_starting_next_item(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        events_log = os.path.join(tmp, "order.log")
        desc_pid_file = os.path.join(tmp, "desc.pid")

        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            v1 = submit(
                TEST_QUEUE,
                [
                    sys.executable, "-c",
                    (
                        "import subprocess, sys; "
                        f"p = subprocess.Popen([sys.executable, '-c', "
                        f"\"import time; time.sleep(0.35); open({events_log!r}, 'a').write('desc_done\\\\n')\"]); "
                        f"open({desc_pid_file!r}, 'w').write(str(p.pid)); "
                        f"open({events_log!r}, 'a').write('leader_done\\n')"
                    ),
                ],
                cwd=tmp, label="leader_with_descendant",
            )
            v2 = submit(
                TEST_QUEUE,
                [sys.executable, "-c", f"open({events_log!r}, 'a').write('item2_start\\n')"],
                cwd=tmp, label="second_item",
            )
            self.assertEqual(wait(v1["id"], stream_log=False), 0)
            self.assertEqual(wait(v2["id"], stream_log=False), 0)

        desc_pid = int(_wait_for_file(desc_pid_file))
        self.assertFalse(pid_alive(desc_pid), "Background descendant still alive after slot released")
        with open(events_log, encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh.read().splitlines() if ln.strip()]
        self.assertEqual(
            lines,
            ["leader_done", "desc_done", "item2_start"],
            f"Second queued item overlapped with first item's background descendant: {lines}",
        )

    def test_cancel_running_item_reaps_entire_process_group_and_advances_queue(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        grandchild_file = os.path.join(tmp, "gc.pid")
        second_marker = os.path.join(tmp, "second_ran.txt")

        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            v1 = submit(
                TEST_QUEUE,
                [
                    sys.executable, "-c",
                    (
                        "import subprocess, sys, time; "
                        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                        f"open({grandchild_file!r}, 'w').write(str(p.pid)); "
                        "time.sleep(30)"
                    ),
                ],
                cwd=tmp, label="cancellable_tree",
            )
            v2 = submit(
                TEST_QUEUE,
                [sys.executable, "-c", f"open({second_marker!r}, 'w').write('ok')"],
                cwd=tmp, label="follow_up",
            )
            gc_pid = int(_wait_for_file(grandchild_file, timeout=5.0))
            cancel(v1["id"])

            self.assertEqual(wait(v1["id"], stream_log=False), EXIT_CANCELLED)
            self.assertEqual(wait(v2["id"], stream_log=False), 0)
            self.assertEqual(status(None, v1["id"], False)["state"], "cancelled")
            self.assertFalse(pid_alive(gc_pid), f"Grandchild {gc_pid} survived running-item cancellation")
            self.assertTrue(os.path.isfile(second_marker))

    def test_timeout_terminates_process_group_logs_notice_and_exits_124(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        child_file = os.path.join(tmp, "timeout_child.pid")

        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            v1 = submit(
                TEST_QUEUE,
                [
                    sys.executable, "-c",
                    (
                        "import subprocess, sys, time; "
                        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                        f"open({child_file!r}, 'w').write(str(p.pid)); "
                        "time.sleep(30)"
                    ),
                ],
                cwd=tmp, timeout=0.45, label="will_timeout",
            )
            child_pid = int(_wait_for_file(child_file, timeout=5.0))
            rc = wait(v1["id"], stream_log=False)
            self.assertEqual(rc, EXIT_TIMEOUT)
            self.assertEqual(status(None, v1["id"], False)["state"], "timeout")
            self.assertFalse(pid_alive(child_pid), f"Child {child_pid} survived command timeout")
            with open(v1["log"], encoding="utf-8") as fh:
                log_text = fh.read()
            self.assertIn("time limit", log_text)

    def test_worker_sigkill_triggers_pipe_eof_watchdog_and_recovers_queue_without_head_of_line_blocking(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        user_pid_file = os.path.join(tmp, "user_cmd.pid")
        next_marker = os.path.join(tmp, "after_sigkill.txt")

        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            v1 = submit(
                TEST_QUEUE,
                [
                    sys.executable, "-c",
                    (
                        "import os, subprocess, sys, time; "
                        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                        f"open({user_pid_file!r}, 'w').write(f'{{os.getpid()}} {{p.pid}}'); "
                        "time.sleep(30)"
                    ),
                ],
                cwd=tmp, label="worker_sigkill_victim",
            )
            v2 = submit(
                TEST_QUEUE,
                [sys.executable, "-c", f"open({next_marker!r}, 'w').write('recovered')"],
                cwd=tmp, label="next_after_sigkill",
            )
            raw_pids = _wait_for_file(user_pid_file, timeout=5.0)
            leader_pid, child_pid = (int(tok) for tok in raw_pids.split())

            # Wait until SQLite records worker_pid on the running item, then SIGKILL the worker directly.
            deadline = time.monotonic() + 5.0
            worker_pid: int | None = None
            while time.monotonic() < deadline:
                snap1 = status(None, v1["id"], False)
                if snap1["state"] == "running" and isinstance(snap1.get("worker_pid"), int):
                    worker_pid = int(snap1["worker_pid"])
                    break
                time.sleep(0.02)
            assert worker_pid is not None and worker_pid > 0

            os.kill(worker_pid, signal.SIGKILL)

            # Next item must recover the abandoned slot automatically and complete with exit 0.
            self.assertEqual(wait(v2["id"], timeout=10.0, stream_log=False), 0)
            self.assertEqual(wait(v1["id"], timeout=5.0, stream_log=False), EXIT_ABANDONED)
            self.assertEqual(status(None, v1["id"], False)["state"], "abandoned")
            self.assertTrue(os.path.isfile(next_marker))

            # Pipe-EOF watchdog must have terminated both the user command and its child process.
            reap_deadline = time.monotonic() + 3.0
            while time.monotonic() < reap_deadline and (pid_alive(leader_pid) or pid_alive(child_pid)):
                time.sleep(0.02)
            self.assertFalse(pid_alive(leader_pid), f"User command {leader_pid} survived worker SIGKILL")
            self.assertFalse(pid_alive(child_pid), f"Descendant {child_pid} survived worker SIGKILL")

    def test_double_sigkill_recovery_reaps_verified_pgid_and_skips_reused_pid(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")

        # 1. Verified orphaned process group (matching child_start_id) is terminated during recovery.
        orphan = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        # 2. Unrelated live process (simulating PID reuse with mismatched start_id) must NOT be signaled.
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try:
            with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
                store = QueueStore(TEST_QUEUE)
                it_orphan = store.enqueue(["sleep", "30"], cwd=tmp, timeout_sec=60.0, label="orphan", submitter_pid=os.getpid())
                store.claim_next_queued(worker_pid=999999)
                store.record_child_pgid(it_orphan["seq"], orphan.pid, work_queue._process_start_id(orphan.pid))

                it_reused = store.enqueue(["sleep", "30"], cwd=tmp, timeout_sec=60.0, label="reused", submitter_pid=os.getpid())
                with store._connect() as conn:
                    conn.execute(
                        "UPDATE items SET state='running', started_at=?, worker_pid=?, child_pgid=?, child_start_id=? WHERE seq=?",
                        (time.time(), 999998, unrelated.pid, "Mon Jan  1 00:00:00 1990", it_reused["seq"]),
                    )

                recovered = store.recover_stranded_running()
                self.assertEqual([it["state"] for it in recovered], ["abandoned", "abandoned"])

            orphan.wait(timeout=3.0)
            self.assertIsNotNone(orphan.poll(), "Verified orphan process group survived crash recovery")
            self.assertIsNone(unrelated.poll(), "Crash recovery signaled an unrelated process with mismatched start time")
        finally:
            for proc in (orphan, unrelated):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)

    def test_missing_binary_flushes_log_before_terminal_commit_and_worker_error_never_strands_slot(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")

        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            # 1. Nonexistent binary writes error to log before terminal commit and exits 127.
            v_miss = submit(TEST_QUEUE, ["/nonexistent/auto-refine-missing-binary"], cwd=tmp, label="missing_bin")
            self.assertEqual(wait(v_miss["id"], stream_log=False), 127)
            self.assertEqual(status(None, v_miss["id"], False)["state"], "done")
            with open(v_miss["log"], encoding="utf-8") as fh:
                self.assertIn("failed to start command", fh.read())

            # 2. Unexpected worker exception during execution transitions item -> abandoned and releases lease.
            store = QueueStore(TEST_QUEUE)
            it_boom = store.enqueue([sys.executable, "-c", "pass"], cwd=tmp, timeout_sec=30.0, label="boom", submitter_pid=os.getpid())
            it_ok = store.enqueue([sys.executable, "-c", "print('ok')"], cwd=tmp, timeout_sec=30.0, label="ok", submitter_pid=os.getpid())

            worker = QueueWorker(TEST_QUEUE)
            with mock.patch.object(QueueWorker, "_execute_item", side_effect=RuntimeError("simulated worker crash")):
                with self.assertRaises(RuntimeError):
                    worker.serve()

            # Failed item must be abandoned (never stranded running) and WorkerLease must be released.
            self.assertEqual(store.read_item(it_boom["seq"])["state"], "abandoned")  # type: ignore[index]
            self.assertFalse(work_queue.WorkerLease.is_held(store.lock_path))

            # Next item runs cleanly with zero stall.
            self.assertEqual(wait(it_ok["id"], timeout=5.0, stream_log=False), 0)
            drain_deadline = time.monotonic() + 2.0
            while time.monotonic() < drain_deadline and work_queue.WorkerLease.is_held(store.lock_path):
                time.sleep(0.02)

    def test_unified_cli_capture_slice_passes_explicit_argv_to_ensure_queued(self) -> None:
        tmp = make_temp_dir(self)
        if SCRIPTS_DIR not in sys.path:
            sys.path.insert(0, SCRIPTS_DIR)
        import autorefine  # noqa: E402

        captured_cmd: dict[str, object] = {}

        def _fake_run(self_runner: WorkQueueRunner, command: list[str], **kwargs: object) -> int:
            captured_cmd["command"] = command
            return 0

        with (
            mock.patch.object(sys, "argv", ["embedding_host.py", "--unrelated-flag"]),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(WorkQueueRunner, "run", autospec=True, side_effect=_fake_run),
        ):
            os.environ.pop(work_queue.ENV_SWITCH, None)
            os.environ.pop(work_queue.ENV_ITEM, None)
            with self.assertRaises(SystemExit) as cm:
                autorefine.main(["capture", "slice", "--run-dir", tmp])

        self.assertEqual(cm.exception.code, 0)
        cmd = list(captured_cmd.get("command") or [])
        self.assertTrue(
            cmd and cmd[1].endswith("autorefine.py") and cmd[2:4] == ["capture", "slice"],
            f"Expected queued command to invoke autorefine.py capture slice, got {cmd!r}",
        )


if __name__ == "__main__":
    unittest.main()
