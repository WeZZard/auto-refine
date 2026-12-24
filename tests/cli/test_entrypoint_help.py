"""Command-line help flag smoke checks for every entrypoint in core/scripts."""

from __future__ import annotations

import os
import subprocess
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

    def test_every_entrypoint_help_exits_zero_under_system_python_3_9(self) -> None:
        system_python = "/usr/bin/python3"
        if not os.path.isfile(system_python):
            self.skipTest("/usr/bin/python3 is not installed on this host")
        scripts = sorted(
            fn
            for fn in os.listdir(SCRIPTS_DIR)
            if fn.endswith(".py") and os.path.isfile(os.path.join(SCRIPTS_DIR, fn))
        )
        clean_env = {"PATH": os.environ["PATH"]}
        for script_name in scripts:
            with self.subTest(interpreter=system_python, script=script_name):
                proc = subprocess.run(
                    [system_python, os.path.join(SCRIPTS_DIR, script_name), "--help"],
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("usage:", proc.stdout.lower())
