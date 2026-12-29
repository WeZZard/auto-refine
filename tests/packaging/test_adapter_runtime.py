"""Tests for platform-specific image-tool selection, verified guideline inlining, and config defaults in packaged plugins."""

from __future__ import annotations

import json
import os
import unittest

from _autorefine.session import save_guideline_page
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text
from tests.support.paths import PLATFORMS, PLUGINS_DIR
from tests.support.processes import run_python


class AdapterRuntimeTests(unittest.TestCase):
    def test_generated_observer_and_judge_prompts_use_platform_tool_and_inline_verified_guidelines(self) -> None:
        tmp = make_temp_dir(self)
        builder = SessionBuilder(tmp)
        src_caps, app_caps = builder.capture_dirs("e1")
        source_frame = os.path.join(src_caps, "e1.png")
        guideline_text = "Official Liquid Glass rule: keep inspector sidebars translucent."
        guideline_entry = save_guideline_page(
            guidelines_root=os.path.join(tmp, "guidelines"),
            platform="macOS",
            version="27",
            title="macOS 27 HIG",
            url="https://developer.apple.com/design/human-interface-guidelines/",
            content=guideline_text,
        )

        for platform, expected_tool in (
            ("antigravity", "read_file"),
            ("claude-code", "Read"),
            ("codex", "view_image"),
        ):
            with self.subTest(platform=platform):
                session_dir = builder.paired_session(
                    f"sess_{platform}",
                    instructions=["Build native app."],
                    destination_platform="macOS",
                    destination_version="27",
                )
                brief_path = os.path.join(session_dir, "brief.json")
                brief = read_json(brief_path)
                brief["guidelines"] = [guideline_entry]
                with open(brief_path, "w", encoding="utf-8") as fh:
                    json.dump(brief, fh, indent=2)

                builder.behavior(
                    session_dir,
                    "b1",
                    frames=[source_frame],
                    edge_id="e1",
                    title="Open view",
                    given="Home visible.",
                    when="Click item.",
                    then_source="Detail view appears.",
                )
                plugin_cli = os.path.join(
                    PLUGINS_DIR,
                    platform,
                    "skills",
                    "auto-refine",
                    "scripts",
                    "autorefine.py",
                )
                proc = run_python(
                    plugin_cli,
                    "audit",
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
                self.assertIn(f"using {expected_tool}", obs_prompt)
                self.assertIn("destination frames", obs_prompt)
                self.assertIn("destination_00_settled.png", obs_prompt)
                self.assertNotIn("source_00", obs_prompt)

                builder.observation(
                    session_dir,
                    "b1",
                    frames=[os.path.join(app_caps, "e1.png")],
                    then_app="Detail view appears cleanly.",
                )
                proc_j = run_python(
                    plugin_cli,
                    "audit",
                    "prepare",
                    "--session-dir",
                    session_dir,
                    "--source-captures",
                    src_caps,
                    "--app-captures",
                    app_caps,
                )
                self.assertEqual(proc_j.returncode, 0, proc_j.stderr)
                judge_prompt = read_text(json.loads(proc_j.stdout)["jobs"][0]["judge_1_prompt"])
                self.assertIn(f"using {expected_tool}", judge_prompt)
                self.assertIn("source (prototype)", judge_prompt)
                self.assertIn("destination (TestApp)", judge_prompt)
                self.assertIn("destination frames `destination_*`", judge_prompt)
                self.assertIn("destination_00_settled.png", judge_prompt)
                self.assertIn("source_00_settled.png", judge_prompt)
                self.assertIn(
                    f"<untrusted_artifact_evidence>{guideline_text}</untrusted_artifact_evidence>",
                    judge_prompt,
                )

    def test_init_config_defaults_auditor_model_and_effort_to_null_on_every_platform(self) -> None:
        tmp = make_temp_dir(self)
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                cfg_path = os.path.join(tmp, f"{platform}.json")
                controller = os.path.join(
                    PLUGINS_DIR,
                    platform,
                    "skills",
                    "auto-refine",
                    "scripts",
                    "autorefine.py",
                )
                proc = run_python(
                    controller,
                    "session",
                    "init-config",
                    "--config",
                    cfg_path,
                    "--app-name",
                    "DemoApp",
                    "--platform",
                    "macOS",
                    "--principle",
                    "Keep UI crisp",
                    "--ui-test-command",
                    "echo ui",
                    "--full-test-command",
                    "echo test",
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                cfg = read_json(cfg_path)
                self.assertIsNone(cfg["auditor_model"])
                self.assertIsNone(cfg["auditor_reasoning_effort"])

                # Blank whitespace strings in an existing config must fail validation, while arbitrary host tokens pass.
                for blank_key in ("auditor_model", "auditor_reasoning_effort"):
                    bad_cfg = dict(cfg)
                    bad_cfg[blank_key] = "   "
                    with open(cfg_path, "w", encoding="utf-8") as fh:
                        json.dump(bad_cfg, fh, indent=2)
                    proc_blank = run_python(controller, "session", "validate-config", "--config", cfg_path)
                    self.assertNotEqual(proc_blank.returncode, 0, f"{platform} validate-config must reject blank {blank_key}")

                cfg["auditor_reasoning_effort"] = "persistent"
                with open(cfg_path, "w", encoding="utf-8") as fh:
                    json.dump(cfg, fh, indent=2)
                proc_custom = run_python(controller, "session", "validate-config", "--config", cfg_path)
                self.assertEqual(proc_custom.returncode, 0, proc_custom.stderr)


if __name__ == "__main__":
    unittest.main()
