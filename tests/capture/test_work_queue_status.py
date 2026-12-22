"""Unit tests for read-only work-queue status inspection versus explicit dead-runner pruning."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from _autorefine.capture.queue_runner import prune_queues, status
from _autorefine.capture.queue_store import ENV_ROOT, TEST_QUEUE, item_paths, save_item


class WorkQueueStatusIsolationTests(unittest.TestCase):
    def test_status_is_read_only_and_prune_preserves_live_runner_pids(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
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


if __name__ == "__main__":
    unittest.main()
