"""Tests enforcing the 500-line size limit on governed Python modules."""

from __future__ import annotations

import os
import unittest

from tests.support.files import read_text
from tests.support.paths import CORE_DIR, REPO_ROOT, TESTS_DIR, TOOLS_DIR

MAX_MODULE_LINES = 500


def _iter_py_files(root: str) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                found.append(os.path.join(dirpath, fn))
    return sorted(found)


class ModuleSizeTests(unittest.TestCase):
    def test_every_governed_python_module_is_under_500_lines(self) -> None:
        governed = (
            _iter_py_files(CORE_DIR)
            + [os.path.join(TOOLS_DIR, "build_plugins.py")]
            + _iter_py_files(TESTS_DIR)
        )
        oversized: list[str] = []
        for path in governed:
            line_count = len(read_text(path).splitlines())
            if line_count >= MAX_MODULE_LINES:
                rel = os.path.relpath(path, REPO_ROOT)
                oversized.append(f"{rel} ({line_count} lines >= {MAX_MODULE_LINES})")

        self.assertEqual(
            oversized,
            [],
            "Modules exceeding 500-line ceiling:\n" + "\n".join(oversized),
        )


if __name__ == "__main__":
    unittest.main()
