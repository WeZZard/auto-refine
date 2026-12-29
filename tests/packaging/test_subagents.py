"""Tests for runtime-assembled read-only evaluator prompts across all plugin targets."""

from __future__ import annotations

import os
import unittest

from tests.support.files import read_text
from tests.support.paths import PLATFORMS, PLUGINS_DIR

EVALUATOR_ROLES = ("observer", "judge")
EXPECTED_READ_TOOLS = {
    "antigravity": "`read_file`",
    "claude-code": "`Read`",
    "codex": "`view_image` (with full detail)",
}


class SubagentPackagingTests(unittest.TestCase):
    def test_no_static_agent_directories_are_shipped(self) -> None:
        for platform in PLATFORMS:
            for dirname in ("agents", "codex-agents"):
                path = os.path.join(PLUGINS_DIR, platform, dirname)
                self.assertFalse(os.path.exists(path), f"Unexpected static agent directory shipped: {path}")

    def test_all_platforms_ship_read_only_evaluator_reference_prompts(self) -> None:
        for platform in PLATFORMS:
            refs_dir = os.path.join(PLUGINS_DIR, platform, "skills", "auto-refine", "references")
            expected_tool = EXPECTED_READ_TOOLS[platform]
            for role in EVALUATOR_ROLES:
                with self.subTest(platform=platform, role=role):
                    path = os.path.join(refs_dir, f"{role}-prompt.md")
                    self.assertTrue(os.path.isfile(path), f"Missing evaluator prompt reference: {path}")
                    content = read_text(path)
                    self.assertIn(expected_tool, content)
                    self.assertIn("NEVER** edit files", content)
                    self.assertIn("run shell commands", content)
                    self.assertIn("application source code", content)
                    self.assertIn("AGENTS.md", content)

    def test_antigravity_dispatch_assemble_subagents_portably(self) -> None:
        skill = read_text(os.path.join(PLUGINS_DIR, "antigravity", "skills", "auto-refine", "SKILL.md"))
        section = skill.split("3. **Evaluate the destination", 1)[1].split("4. **Record Defects", 1)[0]

        self.assertIn("define_subagent", section)
        self.assertIn("`EnableWriteTools` / `enable_write_tools: false`", section)
        self.assertIn("`EnableMCPTools` / `enable_mcp_tools: false`", section)
        self.assertIn("`EnableSubagentTools` / `enable_subagent_tools: false`", section)
        self.assertIn("auditor_model", section)
        self.assertIn("exposed `invoke_subagent` model choices", section)
        self.assertIn("ignoring foreign overrides like `opus`", section)
        self.assertIn("no separate reasoning-effort parameter", section)
        self.assertIn("AGENTS.md", section)

        for token in (
            "./references/observer-prompt.md",
            "./references/judge-prompt.md",
            "observe_app_prompt.md",
            "judge_1_prompt.md",
            "judge_2_prompt.md",
            "judge_tiebreaker_prompt.md",
        ):
            self.assertIn(token, section)

    def test_claude_code_dispatch_apply_model_effort_and_sequential_rules(self) -> None:
        skill = read_text(os.path.join(PLUGINS_DIR, "claude-code", "skills", "auto-refine", "SKILL.md"))
        section = skill.split("3. **Evaluate the destination", 1)[1].split("4. **Record Defects", 1)[0]

        self.assertIn('subagent_type: "Explore"', section)
        self.assertIn("ignoring Antigravity tier names like `pro`; default `opus`", section)
        self.assertIn("auditor_reasoning_effort", section)
        self.assertIn("`low`, `medium`, `high`, `xhigh`, `max`; falling back to `high`", section)
        self.assertIn("v2.1.292+", section)
        self.assertIn("parallel-read batching", section)

        for token in (
            "./references/observer-prompt.md",
            "./references/judge-prompt.md",
            "observe_app_prompt.md",
            "judge_1_prompt.md",
            "judge_2_prompt.md",
            "judge_tiebreaker_prompt.md",
            "never reusing a prior subagent",
        ):
            self.assertIn(token, section)

    def test_codex_dispatch_inline_prompts_and_enforce_fresh_explorers(self) -> None:
        skill = read_text(os.path.join(PLUGINS_DIR, "codex", "skills", "auto-refine", "SKILL.md"))
        section = skill.split("3. **Evaluate the destination", 1)[1].split("4. **Record Defects", 1)[0]

        self.assertIn("brand-new, non-forked built-in `explorer`", section)
        self.assertIn("ignoring Antigravity tier names like `pro`; default: inherit session model", section)
        self.assertIn("auditor_reasoning_effort", section)
        self.assertIn("supported by the active Codex model (default `high`)", section)
        self.assertIn("no native text-file reader", section)
        self.assertIn("inline the full text", section)
        self.assertIn("view_image", section)

        for token in (
            "./references/observer-prompt.md",
            "./references/judge-prompt.md",
            "observe_app_prompt.md",
            "judge_1_prompt.md",
            "judge_2_prompt.md",
            "judge_tiebreaker_prompt.md",
            "never reuse a prior thread",
        ):
            self.assertIn(token, section)

    def test_no_capture_runner_prompt_is_shipped(self) -> None:
        for platform in PLATFORMS:
            path = os.path.join(
                PLUGINS_DIR,
                platform,
                "skills",
                "auto-refine",
                "references",
                "capture-runner-prompt.md",
            )
            self.assertFalse(os.path.exists(path), f"Unexpected capture-runner prompt file: {path}")

    def test_only_judge_receives_intent_and_the_full_visual_and_comparison_rubrics(self) -> None:
        for platform in PLATFORMS:
            refs = os.path.join(PLUGINS_DIR, platform, "skills", "auto-refine", "references")
            self.assertEqual(sorted(n for n in os.listdir(refs) if n.endswith("-prompt.md")),
                             ["judge-prompt.md", "observer-prompt.md"])
            observer = read_text(os.path.join(refs, "observer-prompt.md"))
            judge = read_text(os.path.join(refs, "judge-prompt.md"))
            for token in ("Intentional Design Context", "Safe Area", "Focus Ring", "3-Frame Motion",
                          "continuity_check", "FRAME MISMATCH", "Product maturity", "Platform differences",
                          '"verdicts"', '"checks"', '"annotations"'):
                self.assertIn(token, judge)
                self.assertNotIn(token, observer)
            for token in ("cited_frames", "then_observed", "obs_01"):
                self.assertIn(token, observer)


if __name__ == "__main__":
    unittest.main()
