"""Tests enforcing the single pinned Python 3.15 runtime and syntax contract across governed Python files."""

from __future__ import annotations

import ast
import os
import sys
import unittest

from tests.support.files import read_text
from tests.support.paths import REPO_ROOT, SCRIPTS_DIR, TESTS_DIR, TOOLS_DIR

PINNED_PYTHON_MAJOR_MINOR = (3, 15)


def _iter_governed_python_files() -> list[str]:
    found: list[str] = []
    build_plugins = os.path.join(TOOLS_DIR, "build_plugins.py")
    if os.path.isfile(build_plugins):
        found.append(build_plugins)
    for root in (SCRIPTS_DIR, TESTS_DIR):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for fn in sorted(filenames):
                if fn.endswith(".py"):
                    found.append(os.path.join(dirpath, fn))
    return sorted(found)


class PythonCompatibilityTests(unittest.TestCase):
    def test_runtime_matches_pinned_python_3_15(self) -> None:
        pin_file = os.path.join(REPO_ROOT, ".python-version")
        self.assertTrue(os.path.isfile(pin_file), "Missing .python-version at repository root")
        pinned = read_text(pin_file).strip()
        expected = f"{PINNED_PYTHON_MAJOR_MINOR[0]}.{PINNED_PYTHON_MAJOR_MINOR[1]}"
        self.assertEqual(pinned, expected)
        self.assertGreaterEqual(
            sys.version_info[:2],
            PINNED_PYTHON_MAJOR_MINOR,
            f"Expected Python {expected}+ runtime, got {sys.version_info.major}.{sys.version_info.minor}",
        )

    def test_governed_python_files_parse_under_python_3_15(self) -> None:
        violations: list[str] = []

        for py_path in _iter_governed_python_files():
            rel = os.path.relpath(py_path, REPO_ROOT)
            source = read_text(py_path)
            try:
                ast.parse(source, filename=rel, feature_version=PINNED_PYTHON_MAJOR_MINOR)
            except SyntaxError as exc:
                violations.append(f"{rel}:{exc.lineno}: {exc.msg}")

        self.assertEqual(
            violations,
            [],
            "Governed Python files failed to parse under Python 3.15:\n" + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
