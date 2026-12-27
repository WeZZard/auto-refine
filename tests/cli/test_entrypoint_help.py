"""Check the usage information shipped with the plugin commands."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import unittest
from unittest import mock

import autorefine
from _autorefine.work_queue import _cli_split_command
from tests.support.files import make_temp_dir, write_text
from tests.support.media import make_png
from tests.support.paths import PROBES_DIR
from tests.support.processes import run_cli, run_web_capture

COMMAND_GROUPS = (
    ("session",),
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


def example_argv(help_text: str) -> list[str]:
    return shlex.split(help_text.split("Example:\n", 1)[1].strip())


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

    def test_every_command_documents_its_arguments_and_has_a_parseable_example(self) -> None:
        # Inspect the actual parsers without running example actions such as installing a recorder.
        commands = {}
        for route in COMMAND_GROUPS:
            if route in (("capture",), ("report",)):  # These two menus dispatch by hand.
                continue
            with mock.patch.object(argparse.ArgumentParser, "parse_args", autospec=True, side_effect=SystemExit) as parse:
                with self.assertRaises(SystemExit):
                    autorefine.main([*route, "--help"])
                parser = parse.call_args.args[0]
            children = next((a.choices for a in parser._actions if isinstance(a, argparse._SubParsersAction)), {})
            for command in children.values() if children else [parser]:
                commands[command.prog] = command

        for name, command in commands.items():
            with self.subTest(command=name):
                self.assertTrue(command.description)
                self.assertEqual([a.dest for a in command._actions if not a.help], [])
                help_text = command.format_help()
                self.assertIn("Example:\n", help_text)
                example = example_argv(help_text)
                prefix = ["python3", *name.split()]
                self.assertEqual(example[:len(prefix)], prefix)
                args = example[len(prefix):]
                if name in ("autorefine.py work-queue submit", "autorefine.py work-queue run"):
                    args, child = _cli_split_command(args)
                    self.assertTrue(child)
                    self.assertIn("-- <command>", help_text)
                command.parse_args(args)

    def test_examples_create_a_project_map_and_record_a_round_together(self) -> None:
        project = make_temp_dir(self)
        write_text(os.path.join(project, "prototype.html"), "<h1>Inbox</h1>")
        variables = {}

        def run_example(group: str, command: str) -> dict:
            route = ["autorefine.py", group, command]
            example = example_argv(run_cli(*route, "--help").stdout)
            self.assertEqual(example[:4], ["python3", *route])
            args = [variables.get(arg, arg) for arg in example[4:]]
            proc = run_cli(*route, *args, cwd=project)
            self.assertEqual(proc.returncode, 0, f"{group} {command}: {proc.stderr}")
            return json.loads(proc.stdout)

        run_example("session", "init-config")
        self.assertTrue(run_example("session", "validate-config")["valid"])
        session_dir = run_example("session", "bootstrap")["session_dir"]
        variables["$session_dir"] = session_dir
        make_png(os.path.join(session_dir, "source", "captures", "inbox.png"))
        make_png(os.path.join(session_dir, "run-1", "inbox.png"))
        for command in ("init", "upsert-node", "upsert-edge", "record-capture", "upsert-behavior",
                        "record-app-observation"):
            run_example("exploration-map", command)
        self.assertTrue(run_example("exploration-map", "validate")["valid"])
        run_example("session", "start-round")
        run_example("session", "record-round")
        self.assertEqual(len(run_example("session", "status")["rounds"]), 1)

    def test_html_help_precedes_file_access_and_browser_launch(self) -> None:
        cwd = make_temp_dir(self)
        short = run_web_capture("-h", cwd=cwd)
        full = run_web_capture("--spec", "missing.json", "--out", "captures", "--help", cwd=cwd)
        self.assertEqual(short.returncode, 0, short.stderr)
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertEqual(short.stdout, full.stdout)
        for term in ("--spec", "--out", "--session-dir", "--mode", "--html", "--scenario", "--max-ms",
                     "inventory", "static", "interaction", "Example spec:"):
            self.assertIn(term, full.stdout)
        self.assertEqual(os.listdir(cwd), [])

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("xcrun"), "Requires macOS and Xcode")
    def test_native_recorder_help_exits_without_recording(self) -> None:
        temp = make_temp_dir(self)
        recorder = os.path.join(temp, "AutoRefineMacRecorder")
        source = os.path.join(PROBES_DIR, "macos", "AutoRefineMacRecorder.m")
        frameworks = ("Foundation", "AppKit", "ScreenCaptureKit", "AVFoundation",
                      "CoreMedia", "CoreVideo", "CoreGraphics", "QuartzCore")
        flags = [arg for name in frameworks for arg in ("-framework", name)]
        subprocess.run(
            ["xcrun", "--sdk", "macosx", "clang", "-fobjc-arc", "-mmacosx-version-min=15.0",
             "-Wno-deprecated-declarations", f"-fmodules-cache-path={temp}/modules", *flags, source, "-o", recorder],
            check=True,
        )
        for flag in ("--help", "-h"):
            proc = subprocess.run(
                [recorder, "--output", "capture.mp4", flag], cwd=temp, text=True, capture_output=True, timeout=5,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for term in ("--check-permission", "--request-permission", "--smoke-frame", "--output", "--control-socket"):
                self.assertIn(term, proc.stdout)
            self.assertFalse(os.path.exists(os.path.join(temp, "capture.mp4")))


if __name__ == "__main__":
    unittest.main()
