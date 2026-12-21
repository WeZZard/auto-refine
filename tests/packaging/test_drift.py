"""Tests that committed plugin outputs have zero drift from core sources."""

from __future__ import annotations

import os
import unittest

from tests.support.paths import TOOLS_DIR
from tests.support.processes import run_python


class PluginDriftTests(unittest.TestCase):
    def test_build_plugins_check_reports_zero_drift(self) -> None:
        proc = run_python(os.path.join(TOOLS_DIR, "build_plugins.py"), "--check")
        self.assertEqual(
            proc.returncode,
            0,
            f"build_plugins.py --check reported drift:\n{proc.stdout}\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
