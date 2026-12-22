"""Tests for runtime-assembled read-only evaluator prompts across all plugin targets."""

from __future__ import annotations

import os
import unittest

from tests.support.files import read_text
from tests.support.paths import PLATFORMS, PLUGINS_DIR

EVALUATOR_ROLES = ("visual-auditor", "behavior-observer", "behavior-judge")
PAIRED_ROLES = ("behavior-observer", "behavior-judge")
SINGLE_APP_VERDICT_LINE = "**Overall Verdict per Job / Item:** `PASS` or `FAIL`"
EXPECTED_READ_TOOLS = {
    "antigravity": "`read_file`",
    "claude-code": "`Read`",
    "codex": "`view_image` (with full detail)",
}


def _split_dispatch_sections(skill_md: str) -> tuple[str, str]:
    paired_marker = "**Paired sessions (`product_a.self_reference == false`):**"
    single_marker = "**App-only refinement sessions (`self_reference == true`):**"
    after_marker = "4. **Capture Before Evidence"
    p_idx = skill_md.index(paired_marker)
    s_idx = skill_md.index(single_marker, p_idx)
    e_idx = skill_md.index(after_marker, s_idx)
    return skill_md[p_idx:s_idx], skill_md[s_idx:e_idx]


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

    def test_antigravity_paired_and_single_dispatch_assemble_subagents_portably(self) -> None:
        skill = read_text(os.path.join(PLUGINS_DIR, "antigravity", "skills", "auto-refine", "SKILL.md"))
        paired, single = _split_dispatch_sections(skill)

        for section_name, section in (("paired", paired), ("single", single)):
            with self.subTest(section=section_name):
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
            "./references/behavior-observer-prompt.md",
            "./references/behavior-judge-prompt.md",
            "observe_app_prompt.md",
            "judge_1_prompt.md",
            "judge_2_prompt.md",
            "judge_tiebreaker_prompt.md",
        ):
            self.assertIn(token, paired)
        self.assertIn("./references/visual-auditor-prompt.md", single)

    def test_claude_code_paired_and_single_dispatch_apply_model_effort_and_sequential_rules(self) -> None:
        skill = read_text(os.path.join(PLUGINS_DIR, "claude-code", "skills", "auto-refine", "SKILL.md"))
        paired, single = _split_dispatch_sections(skill)

        for section_name, section in (("paired", paired), ("single", single)):
            with self.subTest(section=section_name):
                self.assertIn('subagent_type: "Explore"', section)
                self.assertIn("ignoring Antigravity tier names like `pro`; default `opus`", section)
                self.assertIn("auditor_reasoning_effort", section)
                self.assertIn("`low`, `medium`, `high`, `xhigh`, `max`; falling back to `high`", section)
                self.assertIn("v2.1.292+", section)
                self.assertIn("parallel-read batching", section)

        for token in (
            "./references/behavior-observer-prompt.md",
            "./references/behavior-judge-prompt.md",
            "observe_app_prompt.md",
            "judge_1_prompt.md",
            "judge_2_prompt.md",
            "judge_tiebreaker_prompt.md",
            "never reusing a prior subagent",
        ):
            self.assertIn(token, paired)
        self.assertIn("./references/visual-auditor-prompt.md", single)

    def test_codex_paired_and_single_dispatch_inline_prompts_and_enforce_fresh_explorers(self) -> None:
        skill = read_text(os.path.join(PLUGINS_DIR, "codex", "skills", "auto-refine", "SKILL.md"))
        paired, single = _split_dispatch_sections(skill)

        for section_name, section in (("paired", paired), ("single", single)):
            with self.subTest(section=section_name):
                self.assertIn("brand-new, non-forked built-in `explorer`", section)
                self.assertIn("ignoring Antigravity tier names like `pro`; default: inherit session model", section)
                self.assertIn("auditor_reasoning_effort", section)
                self.assertIn("supported by the active Codex model (default `high`)", section)
                self.assertIn("no native text-file reader", section)
                self.assertIn("inline the full text", section)
                self.assertIn("view_image", section)

        for token in (
            "./references/behavior-observer-prompt.md",
            "./references/behavior-judge-prompt.md",
            "observe_app_prompt.md",
            "judge_1_prompt.md",
            "judge_2_prompt.md",
            "judge_tiebreaker_prompt.md",
            "never reuse a prior thread",
        ):
            self.assertIn(token, paired)
        self.assertIn("./references/visual-auditor-prompt.md", single)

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

    def test_observer_and_judge_exclude_single_app_verdict_schema(self) -> None:
        for platform in PLATFORMS:
            refs_dir = os.path.join(PLUGINS_DIR, platform, "skills", "auto-refine", "references")
            auditor_path = os.path.join(refs_dir, "visual-auditor-prompt.md")
            self.assertIn(
                SINGLE_APP_VERDICT_LINE,
                read_text(auditor_path),
                "Sentinel single-app verdict line must exist in visual-auditor-prompt.md so exclusion is non-vacuous",
            )
            for role in PAIRED_ROLES:
                path = os.path.join(refs_dir, f"{role}-prompt.md")
                with self.subTest(platform=platform, role=role):
                    self.assertTrue(os.path.isfile(path), f"Missing paired evaluator prompt: {path}")
                    self.assertNotIn(SINGLE_APP_VERDICT_LINE, read_text(path))


if __name__ == "__main__":
    unittest.main()
