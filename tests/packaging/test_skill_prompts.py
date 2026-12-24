"""Tests for required CLI and workflow instructions in skill prompts."""

from __future__ import annotations

import os
import unittest

from tests.support.files import read_text
from tests.support.paths import PLATFORMS, PLUGINS_DIR, PROMPTS_DIR

FORBIDDEN_DOCTOR_SHORTCUT = "If `doctor` returns `0`, skip directly to Step 2.6."


class SkillPromptTests(unittest.TestCase):
    def test_prompts_document_target_fps_and_prepare_audit_jobs(self) -> None:
        self.assertIn("target_fps", read_text(os.path.join(PROMPTS_DIR, "ui-capture.skill.md")))
        self.assertIn("autorefine.py capture slice", read_text(os.path.join(PROMPTS_DIR, "auto-refine.skill.md")))

        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                ui_capture_skill = read_text(
                    os.path.join(PLUGINS_DIR, platform, "skills", "ui-capture", "SKILL.md")
                )
                auto_refine_skill = read_text(
                    os.path.join(PLUGINS_DIR, platform, "skills", "auto-refine", "SKILL.md")
                )
                self.assertIn("target_fps", ui_capture_skill)
                self.assertIn("autorefine.py capture slice", auto_refine_skill)

    def test_preflight_prompt_does_not_skip_setup_when_doctor_passes(self) -> None:
        self.assertNotIn(
            FORBIDDEN_DOCTOR_SHORTCUT,
            read_text(os.path.join(PROMPTS_DIR, "preflight.skill.md")),
        )
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                preflight_skill = read_text(
                    os.path.join(PLUGINS_DIR, platform, "skills", "preflight", "SKILL.md")
                )
                self.assertNotIn(FORBIDDEN_DOCTOR_SHORTCUT, preflight_skill)


if __name__ == "__main__":
    unittest.main()
