"""Unit tests for filesystem root containment guards in _autorefine.common."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.common import assert_within_real_root

from tests.support.files import write_text


class FilesystemBoundsTests(unittest.TestCase):
    def test_assert_within_real_root_rejects_symlink_outside_root(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        root_dir = os.path.join(tmp, "proto")
        os.makedirs(root_dir)
        outside = write_text(os.path.join(tmp, "secret.js"), "SECRET")
        escaped_link = os.path.join(root_dir, "leak.js")
        os.symlink(outside, escaped_link)

        with self.assertRaises(ValueError):
            assert_within_real_root(os.path.realpath(root_dir), escaped_link)

    def test_assert_within_real_root_rejects_parent_traversal(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        root_dir = os.path.join(tmp, "proto")
        os.makedirs(root_dir)
        outside = write_text(os.path.join(tmp, "outside.js"), "OUTSIDE")
        traversal = os.path.join(root_dir, "..", os.path.basename(outside))

        with self.assertRaises(ValueError):
            assert_within_real_root(os.path.realpath(root_dir), traversal)

    def test_assert_within_real_root_accepts_file_inside_root(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        root_dir = os.path.join(tmp, "proto")
        inside = write_text(os.path.join(root_dir, "assets", "bundle.js"), "window.READY = 1;")

        resolved = assert_within_real_root(os.path.realpath(root_dir), inside)
        self.assertEqual(resolved, os.path.realpath(inside))


if __name__ == "__main__":
    unittest.main()
