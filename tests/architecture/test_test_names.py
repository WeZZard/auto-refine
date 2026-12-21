"""Tests enforcing behavior-descriptive test file, class, and method names."""

from __future__ import annotations

import ast
import os
import re
import unittest

from tests.support.files import read_text
from tests.support.paths import REPO_ROOT, TESTS_DIR

FINDING_CODE_RE = re.compile(r"(^|_)[CHML][0-9]+(_|$)")
NUMBERED_PREFIX_RE = re.compile(r"^test_[0-9]+_")
EXCLUDED_TEST_DIRS = frozenset({"support", "fixtures", "__pycache__"})


def _matches_forbidden_name(name: str) -> bool:
    return bool(FINDING_CODE_RE.search(name) or NUMBERED_PREFIX_RE.search(name))


def _iter_governed_test_files() -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(TESTS_DIR):
        if os.path.abspath(dirpath) == os.path.abspath(TESTS_DIR):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDED_TEST_DIRS]
        else:
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in sorted(filenames):
            if fn.endswith(".py"):
                found.append(os.path.join(dirpath, fn))
    return sorted(found)


class TestNamingArchitectureTests(unittest.TestCase):
    def test_test_files_classes_and_methods_avoid_finding_codes_and_numbered_prefixes(self) -> None:
        violations: list[str] = []

        for py_path in _iter_governed_test_files():
            rel = os.path.relpath(py_path, REPO_ROOT)
            stem = os.path.splitext(os.path.basename(py_path))[0]
            if _matches_forbidden_name(stem):
                violations.append(f"{rel} (file name '{stem}')")

            tree = ast.parse(read_text(py_path), filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef) and _matches_forbidden_name(node.name):
                    violations.append(f"{rel}:{node.lineno} (class '{node.name}')")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name.startswith("test") and _matches_forbidden_name(node.name):
                        violations.append(f"{rel}:{node.lineno} (test method '{node.name}')")

        self.assertEqual(
            violations,
            [],
            "Test names containing review finding codes or numbered prefixes:\n" + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
