"""Unit tests for fork-safe `primitives.locked_file` and `primitives.fsync_dir`."""

from __future__ import annotations

import errno
import fcntl
import os
import unittest
from unittest import mock

from _autorefine import primitives
from tests.support.files import make_temp_dir


class PrimitivesLockingTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork required")
    def test_forked_child_exiting_inherited_locked_file_preserves_parent_kernel_flock(self) -> None:
        tmp = make_temp_dir(self)
        target = os.path.join(tmp, "shared.json")
        lock_file_path = f"{target}.lock"

        def _run_with_child_unwind() -> bool:
            with primitives.locked_file(target):
                r_fd, w_fd = os.pipe()
                cpid = os.fork()
                if cpid == 0:
                    os.close(r_fd)
                    return True
                os.close(w_fd)
                os.waitpid(cpid, 0)
                os.close(r_fd)
                probe_fd = os.open(lock_file_path, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    try:
                        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(probe_fd, fcntl.LOCK_UN)
                        return False
                    except BlockingIOError:
                        return True
                finally:
                    os.close(probe_fd)

        parent_pid = os.getpid()
        parent_still_locked = _run_with_child_unwind()
        if os.getpid() != parent_pid:
            os._exit(0)
        self.assertTrue(
            parent_still_locked,
            "Forked child unwinding inherited locked_file() released parent's kernel flock",
        )

    @unittest.skipUnless(hasattr(os, "fork"), "POSIX fork required")
    def test_locked_file_resets_reentrant_depth_in_forked_child(self) -> None:
        tmp = make_temp_dir(self)
        target = os.path.join(tmp, "state.json")
        with primitives.locked_file(target):
            r_fd, w_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                os.close(r_fd)
                depths = getattr(primitives._FILE_LOCK_THREAD_STATE, "depths", {})
                os.write(w_fd, f"DEPTH={len(depths)}".encode("utf-8"))
                os.close(w_fd)
                os._exit(0)
            os.close(w_fd)
            raw = os.read(r_fd, 64).decode("utf-8")
            os.close(r_fd)
            os.waitpid(pid, 0)
            self.assertEqual(raw, "DEPTH=0", f"Forked child inherited non-zero lock depth: {raw}")

    def test_locked_file_closes_descriptor_once_registers_before_flock_and_fsync_dir_propagates_errors(self) -> None:
        tmp = make_temp_dir(self)
        target = os.path.join(tmp, "lock_fd_check.json")
        opened_fds: list[int] = []
        closed_fds: list[int] = []
        registered_before_flock = {"seen": False}

        real_open = os.open
        real_close = os.close
        real_flock = fcntl.flock

        def _spy_open(path: object, flags: int, mode: int = 0o777) -> int:
            fd = real_open(path, flags, mode)
            if str(path).endswith(".lock"):
                opened_fds.append(fd)
            return fd

        def _spy_close(fd: int) -> None:
            if fd in opened_fds:
                closed_fds.append(fd)
            real_close(fd)

        def _spy_flock(fd: int, op: int) -> None:
            if fd in opened_fds and (op & fcntl.LOCK_EX):
                registered_before_flock["seen"] = fd in primitives._ACTIVE_LOCK_FDS
            real_flock(fd, op)

        with (
            mock.patch.object(os, "open", side_effect=_spy_open),
            mock.patch.object(os, "close", side_effect=_spy_close),
            mock.patch.object(fcntl, "flock", side_effect=_spy_flock),
        ):
            with primitives.locked_file(target):
                pass

        self.assertEqual(len(opened_fds), 1)
        self.assertEqual(closed_fds.count(opened_fds[0]), 1)
        self.assertTrue(registered_before_flock["seen"])

        with mock.patch.object(os, "open", side_effect=PermissionError(errno.EACCES, "denied")):
            with self.assertRaises(PermissionError):
                primitives.fsync_dir(tmp)
        with mock.patch.object(os, "fsync", side_effect=OSError(errno.EBADF, "bad fd")):
            with self.assertRaises(OSError):
                primitives.fsync_dir(tmp)


if __name__ == "__main__":
    unittest.main()
