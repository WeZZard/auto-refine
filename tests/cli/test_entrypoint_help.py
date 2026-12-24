"""Command-line help flag smoke checks for the unified autorefine.py CLI and all command groups."""

from __future__ import annotations

import unittest

from tests.support.processes import run_cli

COMMAND_GROUPS = (
    ("session",),
    ("behaviors",),
    ("defects",),
    ("exploration-map",),
    ("capture",),
    ("capture", "build-ios-probe"),
    ("capture", "build-macos-probe"),
    ("capture", "ios"),
    ("capture", "macos"),
    ("capture", "pack"),
    ("capture", "unpack"),
    ("capture", "slice"),
    ("capture", "check-inputs"),
    ("capture", "check-stale"),
    ("audit",),
    ("report",),
    ("report", "build"),
    ("report", "ensure"),
    ("report", "serve"),
    ("report", "status"),
    ("report", "stop"),
    ("work-queue",),
)


class EntrypointHelpTests(unittest.TestCase):
    def test_unified_cli_and_every_command_group_help_exits_zero(self) -> None:
        root_proc = run_cli("autorefine.py", "--help")
        self.assertEqual(root_proc.returncode, 0, root_proc.stderr)
        self.assertIn("usage:", root_proc.stdout.lower())

        for argv in COMMAND_GROUPS:
            with self.subTest(command=" ".join(argv)):
                proc = run_cli("autorefine.py", *argv, "--help")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("usage:", proc.stdout.lower())


if __name__ == "__main__":
    unittest.main()
