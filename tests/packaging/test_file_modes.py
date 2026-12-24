"""Tests for executable file modes in generated plugins and mode-drift detection."""

from __future__ import annotations

import os
import stat
import sys
import unittest

from tests.support.files import make_temp_dir
from tests.support.paths import PLUGINS_DIR, REPO_ROOT, TOOLS_DIR

if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import build_plugins  # noqa: E402

EXEC_MASK = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
NON_EXECUTABLE_EXTENSIONS = (
    ".html",
    ".json",
    ".md",
    ".toml",
    ".yaml",
    ".yml",
    ".png",
    ".svg",
    ".m",
    ".css",
    ".js",
)


class PluginFileModeTests(unittest.TestCase):
    def test_data_files_are_not_executable(self) -> None:
        executable_data: list[str] = []
        for dirpath, dirnames, filenames in os.walk(PLUGINS_DIR):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            for fn in sorted(filenames):
                if not fn.endswith(NON_EXECUTABLE_EXTENSIONS):
                    continue
                full = os.path.join(dirpath, fn)
                if bool(os.stat(full).st_mode & EXEC_MASK):
                    executable_data.append(os.path.relpath(full, REPO_ROOT))

        self.assertEqual(executable_data, [], f"Data or template files marked executable: {executable_data}")

    def test_entrypoint_scripts_are_executable(self) -> None:
        non_executable_scripts: list[str] = []
        for dirpath, dirnames, filenames in os.walk(PLUGINS_DIR):
            dirnames[:] = [d for d in dirnames if d != "__pycache__"]
            in_autorefine_pkg = "_autorefine" in dirpath.split(os.sep)
            for fn in sorted(filenames):
                is_entrypoint = fn.endswith((".mjs", ".sh")) or (fn.endswith(".py") and not in_autorefine_pkg)
                if not is_entrypoint:
                    continue
                full = os.path.join(dirpath, fn)
                if not bool(os.stat(full).st_mode & EXEC_MASK):
                    non_executable_scripts.append(os.path.relpath(full, REPO_ROOT))

        self.assertEqual(non_executable_scripts, [], f"Entrypoint scripts missing executable bit: {non_executable_scripts}")

    def test_drift_check_detects_mode_changes(self) -> None:
        tmp = make_temp_dir(self)
        build_plugins.build_into(tmp)
        self.assertEqual(build_plugins.check_drift(tmp), [])

        sample_data = os.path.join(
            tmp,
            "plugins",
            "antigravity",
            "skills",
            "auto-refine",
            "scripts",
            "_autorefine",
            "adapter_runtime.json",
        )
        os.chmod(sample_data, os.stat(sample_data).st_mode | stat.S_IXUSR)
        diffs_data = build_plugins.check_drift(tmp)
        self.assertTrue(
            any("adapter_runtime.json" in diff for diff in diffs_data),
            f"Expected mode drift on adapter_runtime.json: {diffs_data}",
        )

        os.chmod(sample_data, os.stat(sample_data).st_mode & ~EXEC_MASK)
        sample_script = os.path.join(
            tmp,
            "plugins",
            "antigravity",
            "skills",
            "auto-refine",
            "scripts",
            "web_capture",
            "html_capture.mjs",
        )
        os.chmod(sample_script, os.stat(sample_script).st_mode & ~EXEC_MASK)
        diffs_script = build_plugins.check_drift(tmp)
        self.assertTrue(
            any("html_capture.mjs" in diff for diff in diffs_script),
            f"Expected mode drift on html_capture.mjs: {diffs_script}",
        )


if __name__ == "__main__":
    unittest.main()
