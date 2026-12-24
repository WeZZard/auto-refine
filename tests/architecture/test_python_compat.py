"""Tests enforcing Python 3.9 syntax compatibility across governed Python files."""

from __future__ import annotations

import ast
import os
import sys
import unittest

from tests.support.files import read_text
from tests.support.paths import REPO_ROOT, SCRIPTS_DIR, TESTS_DIR, TOOLS_DIR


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
    def test_governed_python_files_parse_under_python_3_9(self) -> None:
        violations: list[str] = []

        for py_path in _iter_governed_python_files():
            rel = os.path.relpath(py_path, REPO_ROOT)
            source = read_text(py_path)
            try:
                tree = ast.parse(source, filename=rel, feature_version=(3, 9))
            except SyntaxError as exc:
                violations.append(f"{rel}:{exc.lineno}: {exc.msg}")
                continue

            if sys.version_info >= (3, 12):
                for node in ast.walk(tree):
                    if isinstance(node, ast.FormattedValue):
                        segment = ast.get_source_segment(source, node.value) or ""
                        if "\\" in segment:
                            violations.append(
                                f"{rel}:{node.lineno}: f-string expression contains backslash (incompatible with Python 3.9)"
                            )

        self.assertEqual(
            violations,
            [],
            "Governed Python files incompatible with Python 3.9:\n" + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
