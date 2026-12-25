"""Unit tests for thread-safe, re-entrant `primitives.locked_file`."""

from __future__ import annotations

import os
import threading
import time
import unittest

from _autorefine import primitives
from tests.support.files import make_temp_dir


class PrimitivesLockingTests(unittest.TestCase):
    def test_locked_file_serializes_concurrent_threads_and_allows_same_thread_reentrancy(self) -> None:
        tmp = make_temp_dir(self)
        target = os.path.join(tmp, "shared.json")

        # Same thread can re-enter locked_file without deadlocking.
        with primitives.locked_file(target):
            with primitives.locked_file(target):
                pass

        entered = threading.Event()
        active = {"count": 0, "max": 0}
        guard = threading.Lock()
        errors: list[BaseException] = []

        def _holder() -> None:
            try:
                with primitives.locked_file(target):
                    with guard:
                        active["count"] += 1
                        active["max"] = max(active["max"], active["count"])
                    entered.set()
                    time.sleep(0.08)
                    with guard:
                        active["count"] -= 1
            except BaseException as exc:
                errors.append(exc)

        def _contender() -> None:
            try:
                self.assertTrue(entered.wait(timeout=3.0))
                with primitives.locked_file(target):
                    with guard:
                        active["count"] += 1
                        active["max"] = max(active["max"], active["count"])
                    time.sleep(0.03)
                    with guard:
                        active["count"] -= 1
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_holder)
        t2 = threading.Thread(target=_contender)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual(active["max"], 1)


if __name__ == "__main__":
    unittest.main()
