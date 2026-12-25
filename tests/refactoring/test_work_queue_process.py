"""Process-level integration tests for work-queue supervised launch handshake and process-group reaping."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from _autorefine import work_queue
from _autorefine.work_queue import ENV_ROOT, TEST_QUEUE, item_paths, run_item, save_item
from tests.support.files import make_temp_dir


class WorkQueueProcessSafetyTests(unittest.TestCase):
    def test_runner_handshake_blocks_command_until_pgid_persists_and_reaps_process_group(self) -> None:
        tmp = make_temp_dir(self)
        qroot = os.path.join(tmp, "queues")
        marker = os.path.join(tmp, "should_never_run.txt")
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
                    "label": "gated_cmd",
                    "command": [
                        sys.executable,
                        "-c",
                        f"open({marker!r}, 'w').write('RAN')",
                    ],
                    "cwd": tmp,
                    "timeout_sec": 30.0,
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

            real_update = work_queue.QueueStore.update_item
            failed_pgid = {"done": False}

            def _fail_pgid_update(store: work_queue.QueueStore, seq: int, fallback: dict[str, object], **fields: object) -> None:
                if "pgid" in fields and not failed_pgid["done"]:
                    failed_pgid["done"] = True
                    raise OSError("simulated pgid persist failure")
                real_update(store, seq, fallback, **fields)

            with mock.patch.object(work_queue.QueueStore, "update_item", autospec=True, side_effect=_fail_pgid_update):
                with self.assertRaises(OSError):
                    run_item(TEST_QUEUE, 1)

            self.assertTrue(failed_pgid["done"])
            time.sleep(0.15)
            self.assertFalse(
                os.path.exists(marker),
                "Queued command executed even though pgid persistence failed",
            )

        # Verify _terminate_group waits for / kills grandchildren in the same process group even after leader exits.
        pid_file = os.path.join(tmp, "grandchild.pid")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import os, subprocess, sys; "
                    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                    f"open({pid_file!r}, 'w').write(str(p.pid)); "
                    "sys.exit(0)"
                ),
            ],
            start_new_session=True,
        )
        proc.wait(timeout=5.0)
        deadline = time.monotonic() + 3.0
        while not os.path.exists(pid_file) and time.monotonic() < deadline:
            time.sleep(0.02)
        with open(pid_file, encoding="utf-8") as pfh:
            grandchild_pid = int(pfh.read().strip())
        try:
            work_queue._terminate_group(proc)
            self.assertFalse(
                work_queue.pid_alive(grandchild_pid),
                f"Grandchild pid {grandchild_pid} survived _terminate_group()",
            )
        finally:
            if work_queue.pid_alive(grandchild_pid):
                os.kill(grandchild_pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
