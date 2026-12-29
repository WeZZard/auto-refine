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
    def test_hosts_share_clarification_and_preflight_choices(self) -> None:
        for skill_name, phrases in (
            ("auto-refine", ("ask the user once before the first round", "built-in question tool",
                             "ask in chat", "Never ask the user to approve it")),
            ("preflight", ("only the options for that host", "Skip for now", "built-in choice picker",
                           "short numbered list in chat", "Provide only the selected instructions")),
        ):
            template = read_text(os.path.join(PROMPTS_DIR, f"{skill_name}.skill.md"))
            guidance = next(line for line in template.splitlines() if phrases[0] in line)
            for phrase in phrases:
                self.assertIn(phrase, guidance)
            for platform in PLATFORMS:
                with self.subTest(platform=platform, skill=skill_name):
                    skill = read_text(os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "SKILL.md"))
                    self.assertIn(guidance, skill.splitlines())
                    self.assertNotRegex(skill, r"AskUserQuestion|ask_question")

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
            'autorefine.py" behaviors ',
            "autorefine.py behaviors ",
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
        if re.search(r"\bsource/snapshot\b", session_py):
            violations.append("core/scripts/_autorefine/session.py: stale help text mentioning source/snapshot")

        self.assertEqual(violations, [], "Non-executable or stale CLI docs found:\n" + "\n".join(violations))

    def test_skills_link_only_their_packaged_references_and_point_to_command_help(self) -> None:
        for platform in PLATFORMS:
            for skill_name in ("auto-refine", "preflight", "ui-capture"):
                with self.subTest(platform=platform, skill=skill_name):
                    root = os.path.join(PLUGINS_DIR, platform, "skills", skill_name)
                    skill = read_text(os.path.join(root, "SKILL.md"))
                    self.assertIn('autorefine.py" --help', skill)
                    helper = os.path.join(root, "scripts", "web_capture", "html_capture.mjs")
                    self.assertEqual(os.path.isfile(helper), skill_name == "ui-capture")
                    if skill_name == "ui-capture":
                        self.assertIn('html_capture.mjs" --help', skill)
                        self.assertIn("--print-locked-url", skill)
                        self.assertIn("--session-dir", skill)
                    else:
                        self.assertNotIn("html_capture.mjs", skill)
                    if skill_name == "auto-refine":
                        discovery = read_text(os.path.join(root, "references", "behavior-discovery.md"))
                        self.assertIn("`ui-capture`", discovery)
                        self.assertNotIn("html_capture.mjs", discovery)
                    shipped = {name for name in os.listdir(os.path.join(root, "references")) if name.endswith(".md")}
                    linked = set(re.findall(r"\]\(\./references/([^#)]+\.md)(?:#[^)]*)?\)", skill))
                    self.assertEqual(linked, shipped)

    def test_invalid_cli_inputs_and_malformed_adapter_metadata_exit_two(self) -> None:
        import json
        import tempfile
        from tests.support.paths import SCRIPTS_DIR

        # L-02: invalid --rounds 0 in session bootstrap and duplicate case_id in capture check-inputs return exit 2.
        cli_path = os.path.join(SCRIPTS_DIR, "autorefine.py")
        proc_rounds = subprocess.run(
            [sys.executable, cli_path, "session", "bootstrap", "--task", "demo", "--mode", "rounds", "--rounds", "0"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc_rounds.returncode, 2, f"Expected exit 2 for --rounds 0, got {proc_rounds.returncode}: {proc_rounds.stderr}")

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = os.path.join(tmp, "run-1")
            os.makedirs(os.path.join(run_dir, "cases", "0"), exist_ok=True)
            with open(os.path.join(run_dir, "run_manifest.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {"session_id": "s1", "run_index": 1, "cases": [{"case_id": 0, "exit_code": 0}, {"case_id": "0", "exit_code": 0}]},
                    fh,
                )
            ev_path = os.path.join(run_dir, "cases", "0", "input_events.jsonl")
            with open(ev_path, "w", encoding="utf-8") as fh:
                fh.write('{"t": 1.0, "phase": "test", "class": "pointer", "path": "browser", "target": "btn", "result": {"ok": true}}\n')
            proc_dup = subprocess.run(
                [sys.executable, cli_path, "capture", "check-inputs", "--input-events", ev_path, "--run-dir", run_dir, "--case-id", "0"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_dup.returncode, 2, f"Expected exit 2 on duplicate case_id, got {proc_dup.returncode}: {proc_dup.stderr}")
            self.assertNotIn("Traceback", proc_dup.stderr)

            # L-03: Malformed JSON-array adapter_runtime.json must fail cleanly with exit 2 (never AttributeError).
            fake_scripts = os.path.join(tmp, "fake_scripts")
            os.makedirs(os.path.join(fake_scripts, "_autorefine"), exist_ok=True)
            with open(cli_path, "r", encoding="utf-8") as src, open(os.path.join(fake_scripts, "autorefine.py"), "w", encoding="utf-8") as dst:
                dst.write(src.read())
            with open(os.path.join(fake_scripts, "_autorefine", "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write("")
            with open(os.path.join(fake_scripts, "_autorefine", "adapter_runtime.json"), "w", encoding="utf-8") as fh:
                fh.write('["not", "an", "object"]\n')
            proc_bad_rt = subprocess.run(
                [sys.executable, os.path.join(fake_scripts, "autorefine.py"), "--help"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_bad_rt.returncode, 2, f"Expected exit 2 on malformed adapter_runtime.json, got {proc_bad_rt.returncode}: {proc_bad_rt.stderr}")
            self.assertNotIn("AttributeError", proc_bad_rt.stderr)

            # L-02: capture slice with duplicate canonical case_id must exit 2 without Python traceback.
            proc_slice_dup = subprocess.run(
                [sys.executable, cli_path, "capture", "slice", "--run-dir", run_dir],
                env={**os.environ, "AUTO_REFINE_QUEUE": "off"},
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_slice_dup.returncode, 2, f"Expected exit 2 on slice duplicate case_id, got {proc_slice_dup.returncode}: {proc_slice_dup.stderr}")
            self.assertNotIn("Traceback", proc_slice_dup.stderr)

            # L-03: adapter_runtime.json with missing or null 'modules' must exit 2 instead of enabling all on-disk modules.
            for bad_payload in ("{}\n", '{"modules": null}\n'):
                with open(os.path.join(fake_scripts, "_autorefine", "adapter_runtime.json"), "w", encoding="utf-8") as fh:
                    fh.write(bad_payload)
                proc_miss = subprocess.run(
                    [sys.executable, os.path.join(fake_scripts, "autorefine.py"), "--help"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc_miss.returncode, 2, f"Expected exit 2 for {bad_payload!r}, got {proc_miss.returncode}")

            # adapter_runtime.json occupied by a directory or failing stat() with EIO must fail closed (never discover from disk).
            rt_path = os.path.join(fake_scripts, "_autorefine", "adapter_runtime.json")
            os.unlink(rt_path)
            os.makedirs(rt_path)
            proc_dir_rt = subprocess.run(
                [sys.executable, os.path.join(fake_scripts, "autorefine.py"), "--help"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_dir_rt.returncode, 2, f"Directory adapter_runtime.json fell back to disk discovery: {proc_dir_rt.stdout}")

            os.rmdir(rt_path)
            with open(rt_path, "w", encoding="utf-8") as fh:
                fh.write('{"modules": []}\n')
            eio_script = (
                "import errno, os, sys\n"
                f"sys.path.insert(0, {fake_scripts!r})\n"
                "import autorefine\n"
                "real_stat = os.stat\n"
                f"target = os.path.abspath({rt_path!r})\n"
                "def bad_stat(p, *a, **kw):\n"
                "    if os.path.abspath(str(p)) == target:\n"
                "        raise OSError(errno.EIO, 'io error', str(p))\n"
                "    return real_stat(p, *a, **kw)\n"
                "os.stat = bad_stat\n"
                "raise SystemExit(autorefine.main(['--help']))\n"
            )
            proc_eio_rt = subprocess.run(
                [sys.executable, "-c", eio_script],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_eio_rt.returncode, 2, f"EIO stat on adapter_runtime.json fell back to disk discovery: {proc_eio_rt.stdout}")


if __name__ == "__main__":
    unittest.main()
