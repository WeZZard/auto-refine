"""Tests for shared review jobs, verified guideline inlining and config defaults in packaged plugins."""

from __future__ import annotations

import json
import os
import unittest

from _autorefine.session import save_guideline_page
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text, write_json
from tests.support.paths import PLATFORMS, PLUGINS_DIR
from tests.support.processes import run_python


class AdapterRuntimeTests(unittest.TestCase):
    def test_runtime_metadata_only_identifies_the_host_and_its_modules(self) -> None:
        for platform in PLATFORMS:
            for skill in ("auto-refine", "preflight", "ui-capture"):
                with self.subTest(platform=platform, skill=skill):
                    runtime = read_json(os.path.join(
                        PLUGINS_DIR, platform, "skills", skill, "scripts", "_autorefine", "adapter_runtime.json",
                    ))
                    self.assertEqual(set(runtime), {"platform", "modules"})
                    self.assertEqual(runtime["platform"], platform)
                    self.assertTrue(runtime["modules"])

    def test_review_prompts_and_evidence_revisions_match_across_hosts(self) -> None:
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

        session_dir = builder.paired_session(instructions=["Build native app."])
        brief_path = os.path.join(session_dir, "brief.json")
        brief = read_json(brief_path)
        brief["guidelines"] = [guideline_entry]
        write_json(brief_path, brief)
        builder.behavior(
            session_dir, "b1", frames=[source_frame], edge_id="e1", title="Open view",
            given="Home visible.", when="Click item.", then_source="Detail view appears.",
        )

        def prepare_on_all_hosts() -> dict:
            # Use the same evidence paths so even revisions and staged filenames can be compared.
            results = []
            for platform in PLATFORMS:
                scripts = os.path.join(PLUGINS_DIR, platform, "skills", "auto-refine", "scripts")
                proc = run_python(
                    os.path.join(scripts, "autorefine.py"), "audit", "prepare", "--session-dir", session_dir,
                    "--source-captures", src_caps, "--app-captures", app_caps,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                job = json.loads(proc.stdout)["jobs"][0]
                self.assertNotIn("read_tool", job)
                prompts = [read_text(job["observe_app_prompt"])]
                if job["judge_1_prompt"]:
                    prompts.extend(read_text(job[key]) for key in ("judge_1_prompt", "judge_2_prompt"))
                    plan = read_json(os.path.join(session_dir, "pair_jobs", "internal_plan.json"))
                    prompts.append(plan["edges"]["e1"]["tiebreaker_prompt_body"])
                for prompt in prompts:
                    self.assertIn("most capable built-in image-reading tool", prompt)
                    self.assertIn("one PNG per turn at full detail", prompt)
                    self.assertIn("destination_00_settled.png", prompt)
                    self.assertNotRegex(prompt, r"view_image|read_file|\busing Read\b")
                self.assertNotIn("source_00", prompts[0])
                self.assertNotIn(guideline_text, prompts[0])
                for prompt in prompts[1:]:
                    self.assertIn("source (prototype)", prompt)
                    self.assertIn("destination (TestApp)", prompt)
                    self.assertIn("destination frames `destination_*`", prompt)
                    self.assertIn("source_00_settled.png", prompt)
                    self.assertIn(f"<untrusted_artifact_evidence>{guideline_text}</untrusted_artifact_evidence>", prompt)
                results.append((job, prompts))
                self.assertEqual(results[-1], results[0], platform)
            return results[0][0]

        waiting = prepare_on_all_hosts()
        self.assertIsNone(waiting["judge_1_prompt"])
        builder.observation(session_dir, "b1", frames=waiting["app_frames"], then_app="Detail view appears cleanly.")
        ready = prepare_on_all_hosts()
        self.assertTrue(ready["judge_1_prompt"])
        self.assertTrue(ready["evidence_revisions"]["b1"])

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
