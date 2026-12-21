"""Tests for platform-specific image-tool selection in packaged audit job planners."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import read_text
from tests.support.paths import PLUGINS_DIR
from tests.support.processes import run_python


class AdapterRuntimeTests(unittest.TestCase):
    def test_generated_prompts_use_platform_image_tool(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        builder = SessionBuilder(tmp)
        src_caps, app_caps = builder.capture_dirs("sc1")
        source_frame = os.path.join(src_caps, "sc1.png")

        for platform, expected_tool in (("claude-code", "Read"), ("codex", "view_image")):
            with self.subTest(platform=platform):
                session_dir = builder.paired_session(
                    f"sess_{platform}",
                    instructions=["Build native app."],
                    target_platform="macOS",
                    target_version="27",
                )
                builder.behavior(
                    session_dir,
                    "b1",
                    frames=[source_frame],
                    scenario_id="sc1",
                    title="Open view",
                    given="Home visible.",
                    when="Click item.",
                    then_source="Detail view appears.",
                )
                plugin_planner = os.path.join(
                    PLUGINS_DIR,
                    platform,
                    "skills",
                    "auto-refine",
                    "scripts",
                    "pair_audit_jobs.py",
                )
                proc = run_python(
                    plugin_planner,
                    "prepare",
                    "--session-dir",
                    session_dir,
                    "--source-captures",
                    src_caps,
                    "--app-captures",
                    app_caps,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                obs_prompt = read_text(json.loads(proc.stdout)["jobs"][0]["observe_app_prompt"])
                self.assertIn(expected_tool, obs_prompt, f"{platform} paired prompt must use {expected_tool}")
                self.assertNotIn(
                    "using read_file",
                    obs_prompt,
                    f"{platform} paired prompt must not hardcode read_file",
                )


if __name__ == "__main__":
    unittest.main()
