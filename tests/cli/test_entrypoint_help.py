"""Command-line help flag smoke checks for every entrypoint in core/scripts."""

from __future__ import annotations

import os
import unittest

from tests.support.paths import SCRIPTS_DIR
from tests.support.processes import run_cli


class EntrypointHelpTests(unittest.TestCase):
    def test_every_entrypoint_help_exits_zero(self) -> None:
        scripts = sorted(
            fn
            for fn in os.listdir(SCRIPTS_DIR)
            if fn.endswith(".py") and os.path.isfile(os.path.join(SCRIPTS_DIR, fn))
        )
        self.assertGreater(len(scripts), 0)
        for script_name in scripts:
            with self.subTest(script=script_name):
                proc = run_cli(script_name, "--help")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("usage:", proc.stdout.lower())


if __name__ == "__main__":
    unittest.main()
