"""Unit boundary tests for SQLite WAL QueueStore, WorkerLease, read-only status, and CLI contracts."""

from __future__ import annotations

import io
import os
import sys
import unittest
from unittest import mock

from _autorefine import work_queue
from _autorefine.work_queue import (
    ENV_ROOT,
    EXIT_ABANDONED,
    EXIT_CANCELLED,
    TEST_QUEUE,
    QueueError,
    QueueStore,
    WorkerLease,
    prune_queues,
    status,
)
from tests.support.files import make_temp_dir


class WorkQueueStoreBoundaryTests(unittest.TestCase):
    def test_status_is_strictly_read_only_and_prune_recovers_only_when_lease_is_free(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            # Status on a nonexistent queue creates no files or directories.
            empty_snap = status(TEST_QUEUE, None, False)
            self.assertEqual(empty_snap["queues"][0]["items"], [])
            self.assertFalse(empty_snap["queues"][0]["worker_alive"])
            self.assertFalse(os.path.exists(qroot))

            # Enqueue and transition item 1 -> running (stranded), item 2 -> expired done.
            store = QueueStore(TEST_QUEUE)
            it1 = store.enqueue(["true"], cwd=tmp, timeout_sec=60.0, label="stranded", submitter_pid=os.getpid())
            it2 = store.enqueue(["true"], cwd=tmp, timeout_sec=60.0, label="expired", submitter_pid=os.getpid())
            claimed1 = store.claim_next_queued(worker_pid=os.getpid())
            assert claimed1 is not None and claimed1["seq"] == it1["seq"]
            store.commit_terminal(it2["seq"], state="done", exit_code=0)
            with store._connect() as conn:
                conn.execute("UPDATE items SET finished_at=? WHERE seq=?", (0.0, it2["seq"]))

            # status() must NOT recover stranded items or purge expired items.
            snap = status(TEST_QUEUE, None, False)
            by_id = {it["id"]: it for it in snap["queues"][0]["items"]}
            self.assertEqual(by_id["test.1"]["state"], "running")
            self.assertEqual(by_id["test.2"]["state"], "done")

            # While a live WorkerLease is held, prune_queues() must preserve the running item and only purge expired rows.
            lease = WorkerLease(store.lock_path)
            self.assertTrue(lease.try_acquire())
            try:
                pruned_live = prune_queues(TEST_QUEUE, False)
                live_items = pruned_live["queues"][0]["items"]
                self.assertEqual([it["id"] for it in live_items], ["test.1"])
                self.assertEqual(live_items[0]["state"], "running")
                self.assertTrue(pruned_live["queues"][0]["worker_alive"])
                self.assertFalse(os.path.exists(it2["log"]))
            finally:
                lease.release()

            # Once the WorkerLease is released, prune_queues() immediately recovers the stranded running item.
            pruned_dead = prune_queues(TEST_QUEUE, False)
            dead_items = pruned_dead["queues"][0]["items"]
            self.assertEqual(dead_items[0]["state"], "abandoned")
            self.assertEqual(dead_items[0]["exit_code"], EXIT_ABANDONED)

    def test_fifo_claiming_skips_pre_cancelled_items_and_terminal_commit_preserves_cancel_request(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot}):
            store = QueueStore(TEST_QUEUE)
            it1 = store.enqueue(["true"], cwd=tmp, timeout_sec=60.0, label="one", submitter_pid=os.getpid())
            it2 = store.enqueue(["true"], cwd=tmp, timeout_sec=60.0, label="two", submitter_pid=os.getpid())
            it3 = store.enqueue(["true"], cwd=tmp, timeout_sec=60.0, label="three", submitter_pid=os.getpid())

            # Cancel #2 while still queued.
            cancelled2 = store.request_cancel(it2["seq"])
            self.assertEqual(cancelled2["state"], "cancelled")
            self.assertEqual(cancelled2["exit_code"], EXIT_CANCELLED)

            # Claim #1, mark cancel_requested while running, then commit done/0 -> must persist cancelled/130.
            c1 = store.claim_next_queued(worker_pid=os.getpid())
            assert c1 is not None and c1["seq"] == it1["seq"]
            store.request_cancel(it1["seq"])
            final1 = store.commit_terminal(it1["seq"], state="done", exit_code=0)
            assert final1 is not None
            self.assertEqual(final1["state"], "cancelled")
            self.assertEqual(final1["exit_code"], EXIT_CANCELLED)

            # Next claim must skip #2 and claim #3 in strict FIFO order.
            c3 = store.claim_next_queued(worker_pid=os.getpid())
            assert c3 is not None and c3["seq"] == it3["seq"]
            self.assertIsNone(store.claim_next_queued(worker_pid=os.getpid()))

    def test_worker_lease_mutual_exclusion_across_independent_file_descriptors(self) -> None:
        tmp = make_temp_dir(self)
        with mock.patch.dict(os.environ, {ENV_ROOT: os.path.join(tmp, "queues")}):
            lock_path = QueueStore(TEST_QUEUE).lock_path
            lease_a = WorkerLease(lock_path)
            lease_b = WorkerLease(lock_path)

            self.assertFalse(WorkerLease.is_held(lock_path))
            self.assertTrue(lease_a.try_acquire())
            self.assertTrue(WorkerLease.is_held(lock_path))
            self.assertFalse(lease_b.try_acquire(), "Second WorkerLease acquired an already-held kernel flock")

            lease_a.release()
            self.assertFalse(WorkerLease.is_held(lock_path))
            self.assertTrue(lease_b.try_acquire())
            lease_b.release()

    def test_nested_submit_guard_invalid_internal_cli_and_explicit_ensure_queued_argv(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")

        # Invalid internal _worker / _runner invocations must return usage exit code 2 cleanly.
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(work_queue.cli_main(["_worker"]), 2)
            self.assertEqual(work_queue.cli_main(["_runner", "test", "not-a-number"]), 2)

        # Nested submit into the active queue is rejected; ensure_queued becomes a no-op.
        with mock.patch.dict(os.environ, {ENV_ROOT: qroot, work_queue.ENV_ITEM: TEST_QUEUE}):
            with self.assertRaises(QueueError):
                work_queue.submit(TEST_QUEUE, ["true"])
            work_queue.ensure_queued(label="nested", argv=["capture", "slice"], script_path="/tmp/autorefine.py")

        # Outside the queue, ensure_queued forwards explicit argv/script_path rather than global sys.argv.
        captured: dict[str, object] = {}

        def _fake_run(self_runner: work_queue.WorkQueueRunner, command: list[str], **kwargs: object) -> int:
            captured["command"] = command
            return 0

        with (
            mock.patch.dict(os.environ, {ENV_ROOT: qroot}, clear=False),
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
