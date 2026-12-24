"""Tests for required CLI and workflow instructions in skill prompts."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest

from tests.support.files import read_text
from tests.support.paths import CORE_DIR, PLATFORMS, PLUGINS_DIR, PROMPTS_DIR, REPO_ROOT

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

    def test_claude_code_skills_use_own_skill_script_root_and_ui_capture_resolves_probes(self) -> None:
        for skill_name in ("auto-refine", "preflight", "ui-capture"):
            with self.subTest(skill=skill_name):
                skill_md = read_text(
                    os.path.join(PLUGINS_DIR, "claude-code", "skills", skill_name, "SKILL.md")
                )
                expected_prefix = f"${{CLAUDE_PLUGIN_ROOT}}/skills/{skill_name}/scripts"
                self.assertIn(expected_prefix, skill_md)
                if skill_name != "auto-refine":
                    self.assertNotIn(
                        "${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts",
                        skill_md,
                        f"Claude Code {skill_name}/SKILL.md must point to its own scripts root",
                    )

        # Verify default iOS probe lookup succeeds directly from Claude Code's ui-capture skill slice.
        ui_capture_scripts = os.path.join(PLUGINS_DIR, "claude-code", "skills", "ui-capture", "scripts")
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); "
                "from _autorefine.capture import ProbeToolchain; "
                "print(ProbeToolchain.find_ios_probe_source())",
                ui_capture_scripts,
            ],
            env={"PATH": os.environ["PATH"]},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.isfile(proc.stdout.strip()), f"Resolved probe missing: {proc.stdout!r}")

    def test_prompts_and_references_have_no_misquoted_or_removed_cli_invocations(self) -> None:
        docs: list[str] = []
        for root in (PROMPTS_DIR, os.path.join(CORE_DIR, "references")):
            for fn in sorted(os.listdir(root)):
                if fn.endswith(".md"):
                    docs.append(os.path.join(root, fn))
        for platform in PLATFORMS:
            skills_root = os.path.join(PLUGINS_DIR, platform, "skills")
            for dirpath, _, filenames in os.walk(skills_root):
                for fn in sorted(filenames):
                    if fn.endswith(".md"):
                        docs.append(os.path.join(dirpath, fn))

        misquoted_re = re.compile(r'autorefine\.py\s+[a-z0-9_-]+"')
        stale_scripts = (
            "record_ios_probe.py",
            "record_macos_probe.py",
            "record_<ios|macos>_probe.py",
            "build_macos_probe.py",
            "build_ios_probe.py",
            "refine_controller.py",
            "refine_work_queue.py",
            "build_comparison_report.py",
        )
        stale_subcommands = (
            'autorefine.py" session init ',
            "autorefine.py session init ",
            "rank-images",
            "audit-cluster-sync",
            "<session_dir>/report/summary.md",
        )

        violations: list[str] = []
        for doc_path in docs:
            rel = os.path.relpath(doc_path, REPO_ROOT)
            text = read_text(doc_path)
            for match in misquoted_re.finditer(text):
                violations.append(f"{rel}: misquoted CLI invocation {match.group(0)!r}")
            for token in stale_scripts:
                if token in text:
                    violations.append(f"{rel}: removed script reference {token!r}")
            for token in stale_subcommands:
                if token in text:
                    violations.append(f"{rel}: stale subcommand or path {token!r}")

        session_py = read_text(os.path.join(CORE_DIR, "scripts", "_autorefine", "session.py"))
        if "source/snapshot/" in session_py or "under source/snapshot" in session_py:
            violations.append("core/scripts/_autorefine/session.py: stale help text mentioning source/snapshot")

        self.assertEqual(violations, [], "Non-executable or stale CLI docs found:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
