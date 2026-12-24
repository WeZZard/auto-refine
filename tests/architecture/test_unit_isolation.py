"""Tests enforcing that in-process domain unit tests do not spawn subprocesses."""

from __future__ import annotations

import ast
import os
import unittest

from tests.support.files import read_text
from tests.support.paths import REPO_ROOT, TESTS_DIR

UNIT_DOMAIN_DIRS = (
    "common",
    "ledger",
    "map",
    "session",
    "capture",
    "audit",
    "report",
    "workflows",
)
FORBIDDEN_MODULES = frozenset({"subprocess", "tests.support.processes"})
FORBIDDEN_MEDIA_HELPERS = frozenset({"make_mp4", "make_solid_mp4"})


class UnitTestIsolationTests(unittest.TestCase):
    def test_domain_unit_tests_do_not_import_subprocess_helpers(self) -> None:
        violations: list[str] = []

        for domain in UNIT_DOMAIN_DIRS:
            domain_dir = os.path.join(TESTS_DIR, domain)
            for dirpath, dirnames, filenames in os.walk(domain_dir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in sorted(filenames):
                    if not fn.endswith(".py"):
                        continue
                    py_path = os.path.join(dirpath, fn)
                    rel = os.path.relpath(py_path, REPO_ROOT)
                    tree = ast.parse(read_text(py_path), filename=rel)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Import):
                            for alias in node.names:
                                if alias.name in FORBIDDEN_MODULES or alias.name.startswith("subprocess."):
                                    violations.append(f"{rel}:{node.lineno} imports '{alias.name}'")
                        elif isinstance(node, ast.ImportFrom) and node.module:
                            if node.module in FORBIDDEN_MODULES or node.module.startswith("subprocess."):
                                violations.append(f"{rel}:{node.lineno} imports from '{node.module}'")
                            elif node.module == "tests.support.media":
                                for alias in node.names:
                                    if alias.name in FORBIDDEN_MEDIA_HELPERS:
                                        violations.append(f"{rel}:{node.lineno} imports ffmpeg helper '{alias.name}'")

        self.assertEqual(
            violations,
            [],
            "Domain unit tests must call _autorefine APIs in-process without subprocesses or ffmpeg:\n"
            + "\n".join(violations),
        )


if __name__ == "__main__":
    unittest.main()
