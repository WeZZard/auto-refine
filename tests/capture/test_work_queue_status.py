"""Unit tests for read-only work-queue status inspection versus explicit dead-runner pruning."""

from __future__ import annotations

import errno
import json
import os
import signal
import threading
import time
import unittest

from tests.support.files import make_temp_dir
from unittest import mock

from _autorefine import work_queue
from _autorefine.work_queue import (
    ENV_ROOT,
    TERMINAL_STATES,
    TEST_QUEUE,
    item_paths,
    prune_queues,
    run_item,
    save_item,
    status,
)


class WorkQueueStatusIsolationTests(unittest.TestCase):
    def test_status_is_read_only_and_prune_preserves_live_runner_pids(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            paths_live = item_paths(TEST_QUEUE, 1)
            paths_live["json"].parent.mkdir(parents=True, exist_ok=True)
            stale_ts = time.time() - 120.0
            paths_live["hb"].touch()
            os.utime(paths_live["hb"], (stale_ts, stale_ts))

            save_item(
                {
                    "id": "test.1",
                    "seq": 1,
                    "queue": TEST_QUEUE,
                    "label": "live_sleep_paused",
                    "command": ["true"],
                    "cwd": tmp,
                    "timeout_sec": 600.0,
                    "state": "running",
                    "exit_code": None,
                    "submitted_at": stale_ts,
                    "started_at": stale_ts,
                    "finished_at": None,
                    "submitter_pid": os.getpid(),
                    "runner_pid": os.getpid(),
                    "log": str(paths_live["log"]),
                }
            )

            paths_dead = item_paths(TEST_QUEUE, 2)
            paths_dead["hb"].touch()
            os.utime(paths_dead["hb"], (stale_ts, stale_ts))
            save_item(
                {
                    "id": "test.2",
                    "seq": 2,
                    "queue": TEST_QUEUE,
                    "label": "crashed_worker",
                    "command": ["true"],
                    "cwd": tmp,
                    "timeout_sec": 600.0,
                    "state": "queued",
                    "exit_code": None,
                    "submitted_at": stale_ts,
                    "started_at": None,
                    "finished_at": None,
                    "submitter_pid": os.getpid(),
                    "runner_pid": 99999999,
                    "log": str(paths_dead["log"]),
                }
            )

            # Querying status reports heartbeat_stale without mutating dead or live items on disk.
            snap = status(TEST_QUEUE, None, False)
            items_by_id = {it["id"]: it for it in snap["queues"][0]["items"]}
            self.assertEqual(items_by_id["test.1"]["state"], "running")
            self.assertTrue(items_by_id["test.1"]["heartbeat_stale"])
            self.assertEqual(items_by_id["test.2"]["state"], "queued")
            self.assertTrue(items_by_id["test.2"]["heartbeat_stale"])

            # Explicit prune keeps the live PID running while marking the dead PID abandoned.
            pruned = prune_queues(TEST_QUEUE, False)
            after_by_id = {it["id"]: it for it in pruned["queues"][0]["items"]}
            self.assertEqual(after_by_id["test.1"]["state"], "running")
            self.assertEqual(after_by_id["test.2"]["state"], "abandoned")

    def test_run_item_flushes_log_before_publishing_terminal_state_on_popen_oserror(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))

        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            paths = item_paths(TEST_QUEUE, 1)
            paths["json"].parent.mkdir(parents=True, exist_ok=True)
            save_item(
                {
                    "id": "test.1",
                    "seq": 1,
                    "queue": TEST_QUEUE,
                    "label": "missing_binary",
                    "command": ["/nonexistent/auto-refine-missing-binary"],
                    "cwd": tmp,
                    "timeout_sec": 60.0,
                    "state": "queued",
                    "exit_code": None,
                    "submitted_at": time.time(),
                    "started_at": None,
                    "finished_at": None,
                    "submitter_pid": os.getpid(),
                    "runner_pid": None,
                    "log": str(paths["log"]),
                }
            )

            terminal_observations: list[tuple[str | None, int | None, bytes]] = []
            real_write_item = work_queue.QueueStore.write_item

            def _observe_write_item(store: work_queue.QueueStore, item: dict[str, object]) -> None:
                if item.get("state") in TERMINAL_STATES:
                    log_bytes = paths["log"].read_bytes() if paths["log"].exists() else b""
                    terminal_observations.append((item.get("state"), item.get("exit_code"), log_bytes))
                real_write_item(store, item)

            with (
                mock.patch(
                    "_autorefine.work_queue.subprocess.Popen",
                    side_effect=OSError(errno.ENOENT, "No such file or directory"),
                ),
                mock.patch.object(work_queue.QueueStore, "write_item", autospec=True, side_effect=_observe_write_item),
            ):
                rc = run_item(TEST_QUEUE, 1)

            self.assertEqual(rc, 0)
            self.assertEqual(len(terminal_observations), 1)
            obs_state, obs_exit_code, obs_log_bytes = terminal_observations[0]
            self.assertEqual(obs_state, "done")
            self.assertEqual(obs_exit_code, 127)
            self.assertIn(b"[work-queue] failed to start command:", obs_log_bytes)
            self.assertIn(b"No such file or directory", obs_log_bytes)

            snap = status(TEST_QUEUE, "test.1", False)
            self.assertEqual(snap["state"], "done")
            self.assertEqual(snap["exit_code"], 127)

    def test_queue_store_rejects_writing_item_for_foreign_queue(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            store = work_queue.QueueStore(TEST_QUEUE)
            seed = {
                "id": "test.1",
                "seq": 1,
                "queue": TEST_QUEUE,
                "label": "seed",
                "command": ["true"],
                "cwd": tmp,
                "timeout_sec": 60.0,
                "state": "queued",
                "exit_code": None,
                "submitted_at": time.time(),
                "started_at": None,
                "finished_at": None,
                "submitter_pid": os.getpid(),
                "runner_pid": None,
                "log": str(store.item_paths(1)["log"]),
            }
            store.write_item(seed)

            foreign_item = dict(seed, queue="merge-deadbeef")
            with self.assertRaises(work_queue.QueueError):
                store.write_item(foreign_item)
            with self.assertRaises(work_queue.QueueError):
                store.update_item(1, seed, queue="merge-deadbeef")

            self.assertFalse(os.path.exists(os.path.join(qroot, "merge-deadbeef")))

    def test_queue_store_validates_id_seq_prune_ownership_and_recovers_corrupt_counter(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            store = work_queue.QueueStore(TEST_QUEUE)
            seed = {
                "id": "test.1",
                "seq": 1,
                "queue": TEST_QUEUE,
                "label": "seed",
                "command": ["true"],
                "cwd": tmp,
                "timeout_sec": 60.0,
                "state": "done",
                "exit_code": 0,
                "submitted_at": time.time(),
                "started_at": time.time(),
                "finished_at": time.time(),
                "submitter_pid": os.getpid(),
                "runner_pid": None,
                "log": str(store.item_paths(1)["log"]),
            }
            store.write_item(seed)

            # Mismatched id vs seq must be rejected.
            bad_id = dict(seed, id="test.1", seq=2)
            with self.assertRaises(work_queue.QueueError):
                store.write_item(bad_id)

            # Pruning an expired item belonging to a foreign queue must not unlink test queue's seq=1 files.
            expired_foreign = dict(seed, queue="merge-deadbeef", id="merge-deadbeef.1", finished_at=0.0)
            with self.assertRaises(work_queue.QueueError):
                store.prune([expired_foreign])
            self.assertTrue(store.item_paths(1)["json"].exists())

            # Corrupt next_seq file must recover above max existing seq (2, never colliding with seq=1).
            seq_file = store.queue_dir / "next_seq"
            seq_file.write_text("corrupted\n", encoding="utf-8")
            allocated = store.allocate_seq()
            self.assertEqual(allocated, 2)

    def test_shared_queue_store_instance_serializes_concurrent_threads(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            store = work_queue.QueueStore(TEST_QUEUE)
            first_inside = threading.Event()
            state_guard = threading.Lock()
            active_count = 0
            max_active = 0
            errors: list[BaseException] = []

            def _first_holder() -> None:
                nonlocal active_count, max_active
                try:
                    with store.lock():
                        with state_guard:
                            active_count += 1
                            max_active = max(max_active, active_count)
                        first_inside.set()
                        time.sleep(0.15)
                        with state_guard:
                            active_count -= 1
                except BaseException as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            def _second_contender() -> None:
                nonlocal active_count, max_active
                try:
                    self.assertTrue(first_inside.wait(timeout=5.0))
                    with store.lock():
                        with state_guard:
                            active_count += 1
                            max_active = max(max_active, active_count)
                        time.sleep(0.05)
                        with state_guard:
                            active_count -= 1
                except BaseException as exc:  # pragma: no cover - surfaced below
                    errors.append(exc)

            t1 = threading.Thread(target=_first_holder)
            t2 = threading.Thread(target=_second_contender)
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)

            self.assertEqual(errors, [])
            self.assertEqual(max_active, 1, "Two threads sharing one QueueStore instance entered lock() concurrently")

    def test_queue_store_ignores_noncanonical_files_and_recovers_seq_above_corrupt_canonical_file(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            store = work_queue.QueueStore(TEST_QUEUE)
            paths_live = store.item_paths(1)
            paths_live["log"].parent.mkdir(parents=True, exist_ok=True)
            paths_live["log"].write_text("live log\n", encoding="utf-8")
            live_item = {
                "id": "test.1",
                "seq": 1,
                "queue": TEST_QUEUE,
                "label": "live_item",
                "command": ["true"],
                "cwd": tmp,
                "timeout_sec": 60.0,
                "state": "running",
                "exit_code": None,
                "submitted_at": time.time(),
                "started_at": time.time(),
                "finished_at": None,
                "submitter_pid": os.getpid(),
                "runner_pid": os.getpid(),
                "log": str(paths_live["log"]),
            }
            store.write_item(live_item)

            # Place an expired non-canonical backup JSON claiming seq=1 inside items/ alongside live 00000001.json.
            backup_path = store.items_dir / "backup.json"
            backup_item = dict(live_item, state="done", exit_code=0, finished_at=0.0)
            backup_path.write_text(json.dumps(backup_item), encoding="utf-8")

            # Place an unrelated non-canonical numeric JSON claiming seq=99 (must NOT poison counter recovery).
            noncanonical_num = store.items_dir / "99.json"
            noncanonical_num.write_text(json.dumps(dict(live_item, id="test.99", seq=99)), encoding="utf-8")

            # Place a corrupt canonical item file at seq=5.
            corrupt_canonical = store.items_dir / "00000005.json"
            corrupt_canonical.write_text("{corrupt json", encoding="utf-8")

            loaded = store.load_items()
            self.assertEqual([it["seq"] for it in loaded], [1])
            self.assertEqual(loaded[0]["state"], "running")

            # Pruning must never unlink live seq=1 or its log because of expired backup.json.
            store.prune(loaded)
            self.assertTrue(paths_live["json"].exists())
            self.assertTrue(paths_live["log"].exists())

            # Counter recovery must respect canonical filename 00000005.json (6), ignoring noncanonical 99.json.
            (store.queue_dir / "next_seq").write_text("corrupt\n", encoding="utf-8")
            self.assertEqual(store.allocate_seq(), 6)

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork required")
    def test_locked_file_resets_reentrant_depth_in_forked_child(self) -> None:
        from _autorefine import primitives

        tmp = make_temp_dir(self)
        target = os.path.join(tmp, "state.json")
        with primitives.locked_file(target):
            r_fd, w_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(r_fd)
                depths = getattr(primitives._FILE_LOCK_THREAD_STATE, "depths", {})
                os.write(w_fd, (f"DEPTH={len(depths)}").encode("utf-8"))
                os.close(w_fd)
                os._exit(0)
            os.close(w_fd)
            raw = os.read(r_fd, 64).decode("utf-8")
            os.close(r_fd)
            os.waitpid(pid, 0)
            self.assertEqual(raw, "DEPTH=0", f"Forked child inherited non-zero lock depth: {raw}")

    def test_cli_error_policies_and_explicit_ensure_queued_argv(self) -> None:
        import io
        import sys
        from _autorefine import report

        # Invalid _runner sequence number must return usage exit code 2 instead of uncaught ValueError.
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(work_queue.cli_main(["_runner", "test", "not-a-number"]), 2)

        # Missing session dir in report build CLI must return exit code 2 cleanly instead of traceback.
        tmp = make_temp_dir(self)
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(report.cli_main(["build", "--session-dir", os.path.join(tmp, "missing")]), 2)

        # ensure_queued must honor explicit argv/script_path instead of reading global sys.argv.
        captured: dict[str, object] = {}

        def _fake_run(self_runner: work_queue.WorkQueueRunner, command: list[str], **kwargs: object) -> int:
            captured["command"] = command
            captured["label"] = kwargs.get("label")
            return 0

        with (
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(work_queue.WorkQueueRunner, "run", autospec=True, side_effect=_fake_run),
        ):
            os.environ.pop(work_queue.ENV_SWITCH, None)
            os.environ.pop(work_queue.ENV_ITEM, None)
            with self.assertRaises(SystemExit) as cm:
                work_queue.ensure_queued(
                    label="explicit-slice",
                    argv=["capture", "slice", "--run-dir", "/tmp/run-1"],
                    script_path="/tmp/autorefine.py",
                )
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(
            captured.get("command"),
            [sys.executable, "/tmp/autorefine.py", "capture", "slice", "--run-dir", "/tmp/run-1"],
        )


if __name__ == "__main__":
    unittest.main()
