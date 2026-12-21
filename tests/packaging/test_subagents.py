"""Tests for generated read-only subagent definitions across all plugin targets."""

from __future__ import annotations

import os
import unittest

from tests.support.files import read_text
from tests.support.paths import PLUGINS_DIR

READ_ONLY_SUBAGENTS = ("visual-auditor", "behavior-observer", "behavior-judge")
PAIRED_SUBAGENTS = ("behavior-observer", "behavior-judge")
SINGLE_APP_VERDICT_LINE = "Overall Verdict per Job / Item: `PASS` or `FAIL`"


class SubagentPackagingTests(unittest.TestCase):
    def test_antigravity_subagents_are_sandboxed_without_mcp(self) -> None:
        for agent_name in READ_ONLY_SUBAGENTS:
            with self.subTest(agent=agent_name):
                path = os.path.join(PLUGINS_DIR, "antigravity", "agents", f"{agent_name}.md")
                self.assertTrue(os.path.isfile(path), f"Missing Antigravity subagent: {path}")
                content = read_text(path)
                self.assertIn("inheritMcp: false", content)
                self.assertIn("commandExecutionPolicy: sandbox", content)

    def test_claude_code_subagents_allow_only_read_tool(self) -> None:
        for agent_name in READ_ONLY_SUBAGENTS:
            with self.subTest(agent=agent_name):
                path = os.path.join(PLUGINS_DIR, "claude-code", "agents", f"{agent_name}.md")
                self.assertTrue(os.path.isfile(path), f"Missing Claude Code subagent: {path}")
                content = read_text(path)
                self.assertIn("tools: Read", content)
                self.assertIn("disallowedTools: Write, Edit, Bash", content)

    def test_codex_subagents_are_read_only_with_reference_prompts(self) -> None:
        for agent_name in READ_ONLY_SUBAGENTS:
            with self.subTest(agent=agent_name):
                toml_path = os.path.join(PLUGINS_DIR, "codex", "codex-agents", f"{agent_name}.toml")
                self.assertTrue(os.path.isfile(toml_path), f"Missing Codex subagent config: {toml_path}")
                self.assertIn('sandbox_mode = "read-only"', read_text(toml_path))

                ref_path = os.path.join(
                    PLUGINS_DIR,
                    "codex",
                    "skills",
                    "auto-refine",
                    "references",
                    f"{agent_name}-prompt.md",
                )
                self.assertTrue(os.path.isfile(ref_path), f"Missing Codex reference prompt: {ref_path}")

    def test_no_capture_runner_subagent_is_shipped(self) -> None:
        forbidden_paths = (
            os.path.join(PLUGINS_DIR, "antigravity", "agents", "capture-runner.md"),
            os.path.join(PLUGINS_DIR, "claude-code", "agents", "capture-runner.md"),
            os.path.join(PLUGINS_DIR, "codex", "codex-agents", "capture-runner.toml"),
            os.path.join(PLUGINS_DIR, "codex", "skills", "auto-refine", "references", "capture-runner-prompt.md"),
        )
        for path in forbidden_paths:
            self.assertFalse(os.path.exists(path), f"Unexpected capture-runner subagent file: {path}")

    def test_observer_and_judge_have_single_schema(self) -> None:
        for agent_name in PAIRED_SUBAGENTS:
            agent_files = (
                os.path.join(PLUGINS_DIR, "antigravity", "agents", f"{agent_name}.md"),
                os.path.join(PLUGINS_DIR, "claude-code", "agents", f"{agent_name}.md"),
                os.path.join(PLUGINS_DIR, "codex", "codex-agents", f"{agent_name}.toml"),
                os.path.join(PLUGINS_DIR, "codex", "skills", "auto-refine", "references", f"{agent_name}-prompt.md"),
            )
            for path in agent_files:
                with self.subTest(agent=agent_name, path=os.path.relpath(path, PLUGINS_DIR)):
                    self.assertTrue(os.path.isfile(path), f"Missing paired subagent definition: {path}")
                    self.assertNotIn(SINGLE_APP_VERDICT_LINE, read_text(path))


if __name__ == "__main__":
    unittest.main()
