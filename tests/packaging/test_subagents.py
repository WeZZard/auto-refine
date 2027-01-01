"""Tests for runtime-assembled read-only evaluator prompts across all plugin targets."""

from __future__ import annotations

import os
import unittest

from tests.support.files import read_text
from tests.support.paths import CORE_DIR, PLATFORMS, PLUGINS_DIR, PROMPTS_DIR

EVALUATOR_ROLES = ("observer", "judge")


def _skill(platform: str) -> str:
    return read_text(os.path.join(PLUGINS_DIR, platform, "skills", "auto-refine", "SKILL.md"))


def _reviewer_requirements(skill: str) -> str:
    return skill.split("### Reviewer requirements", 1)[1].split("\n### ", 1)[0]


def _review_workflow(skill: str) -> str:
    return skill.split("### Reduce by observing and judging the integrated build", 1)[1].split("\n### ", 1)[0]


class SubagentPackagingTests(unittest.TestCase):
    def test_no_static_agent_directories_are_shipped(self) -> None:
        for platform in PLATFORMS:
            for dirname in ("agents", "codex-agents"):
                path = os.path.join(PLUGINS_DIR, platform, dirname)
                self.assertFalse(os.path.exists(path), f"Unexpected static agent directory shipped: {path}")

    def test_all_platforms_ship_read_only_evaluator_reference_prompts(self) -> None:
        for platform in PLATFORMS:
            refs_dir = os.path.join(PLUGINS_DIR, platform, "skills", "auto-refine", "references")
            for role in EVALUATOR_ROLES:
                with self.subTest(platform=platform, role=role):
                    path = os.path.join(refs_dir, f"{role}-prompt.md")
                    self.assertTrue(os.path.isfile(path), f"Missing evaluator prompt reference: {path}")
                    content = read_text(path)
                    self.assertEqual(content, read_text(os.path.join(CORE_DIR, "references", f"{role}-prompt.md")))
                    self.assertIn("most capable built-in image-reading tool", content)
                    self.assertIn("one PNG per turn at full detail", content)
                    self.assertNotIn("{{", content)
                    self.assertIn("NEVER** edit files", content)
                    self.assertIn("run shell commands", content)
                    self.assertIn("application source code", content)
                    self.assertIn("AGENTS.md", content)

    def test_hosts_prepare_before_discovery_and_capture_the_build_after_integration(self) -> None:
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                skill = _skill(platform)
                for obsolete in ("paths.json", "--plan", "start-round", "finish-round", "map_version", "code_area"):
                    self.assertNotIn(obsolete, skill)
                workflow = skill
                for step in ("source/metadata.json", "Check progress and recover", "Prepare the baseline",
                             "Discover Behaviors", "ui-capture", "Dispatch journeys", "Implement and integrate",
                             "attach-build", "Observe Build Results", "ui-capture", "audit prepare",
                             "audit reconcile", "Repair, verify and checkpoint"):
                    self.assertIn(step, workflow)
                    workflow = workflow.split(step, 1)[1]

    def test_all_hosts_share_the_review_assignments_and_reconciliation_order(self) -> None:
        workflow = _review_workflow(read_text(os.path.join(PROMPTS_DIR, "auto-refine.skill.md")))
        steps = (
            "audit prepare", "awaiting_app_observation", "./references/observer-prompt.md",
            "observe_app_prompt.md", "observer_trigger_map", "exploration-map record-app-observation",
            "audit prepare", "ready_for_judges", "two independent reviewers", "./references/judge-prompt.md",
            "judge_1_prompt.md", "judge_2_prompt.md", "audit reconcile", "--item-id", "--behavior-id",
            "evidence_revision", "exit 11", "judge_tiebreaker_prompt.md", "original votes unchanged", "exit 14",
        )
        remaining = workflow
        for step in steps:
            with self.subTest(step=step):
                self.assertIn(step, remaining)
                remaining = remaining.split(step, 1)[1]
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                self.assertEqual(_review_workflow(_skill(platform)), workflow)

    def test_every_host_uses_the_shared_reviewer_requirements(self) -> None:
        template = read_text(os.path.join(PROMPTS_DIR, "auto-refine.skill.md"))
        requirements = _reviewer_requirements(template)
        for token in (
            "fresh, isolated, read-only subagent", "permission controls", "full text of its role and job prompts",
            "assigned evidence", "prior judgments", "inherited workspace instructions",
            "most capable built-in image-reading tool", "one PNG per turn at full detail", "Release each subagent",
        ):
            self.assertIn(token, requirements)
        self.assertNotRegex(requirements, r"(?i)observer|judge|tiebreaker|audit (prepare|reconcile)|exit (11|14)")
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                self.assertEqual(_reviewer_requirements(_skill(platform)), requirements)

    def test_every_reviewer_gets_the_top_model_tier_then_its_highest_supported_effort(self) -> None:
        template = read_text(os.path.join(PROMPTS_DIR, "auto-refine.skill.md"))
        requirements = _reviewer_requirements(template)
        rule = next(line for line in requirements.splitlines() if "every reviewer" in line)
        self.assertIn("highest-tier premium model", rule)
        self.assertIn("If the host lets you set reasoning effort for that model", rule)
        self.assertIn("highest supported level", rule)
        self.assertNotRegex(requirements.replace(rule, ""), r"(?i)\b(model|effort)\b|auditor_")
        self.assertNotIn("auditor_model", template)
        self.assertNotIn("auditor_reasoning_effort", template)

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
