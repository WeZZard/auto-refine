"""Subprocess helpers for tests whose subject is a process boundary (CLI, Node capture, packaging, e2e)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

from tests.support.paths import SCRIPTS_DIR, WEB_CAPTURE_MJS


def _find_playwright_node_path() -> str:
    npx_root = os.path.expanduser("~/.npm/_npx")
    if os.path.isdir(npx_root):
        for dirpath, dirnames, _ in os.walk(npx_root):
            if "playwright" in dirnames and os.path.basename(dirpath) == "node_modules":
                return dirpath
    return ""


PLAYWRIGHT_NODE_PATH = _find_playwright_node_path()


def command_env() -> dict[str, str]:
    """Let subprocesses resolve Playwright from the local npm cache."""
    env = os.environ.copy()
    if PLAYWRIGHT_NODE_PATH:
        existing = env.get("NODE_PATH", "")
        env["NODE_PATH"] = PLAYWRIGHT_NODE_PATH + (os.pathsep + existing if existing else "")
    return env


def run_python(script_path: str, *args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run any Python script path as a subprocess and capture its output."""
    return subprocess.run(
        [sys.executable, script_path, *args],
        cwd=cwd,
        env=command_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def run_cli(script_name: str, *args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run `core/scripts/<script_name>` as a subprocess."""
    return run_python(os.path.join(SCRIPTS_DIR, script_name), *args, cwd=cwd)


def run_cli_json(script_name: str, *args: str, expect_rc: int = 0) -> Any:
    """Run a CLI, require exit code `expect_rc`, and return its parsed JSON stdout."""
    proc = run_cli(script_name, *args)
    if proc.returncode != expect_rc:
        raise AssertionError(
            f"{script_name} {' '.join(args)} exited {proc.returncode} (expected {expect_rc})\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return json.loads(proc.stdout) if proc.stdout.strip() else None


def run_web_capture(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run `core/scripts/web_capture/html_capture.mjs` with Playwright on NODE_PATH."""
    return subprocess.run(
        ["node", WEB_CAPTURE_MJS, *args],
        cwd=cwd,
        env=command_env(),
        capture_output=True,
        text=True,
        check=False,
    )
