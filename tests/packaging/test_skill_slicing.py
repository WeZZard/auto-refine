"""Tests for manifest-driven per-skill slicing and standalone packaged autorefine.py execution."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from typing import Any

from tests.support.files import make_temp_dir, read_json
from tests.support.paths import CORE_DIR, PLATFORMS, PLUGINS_DIR, REPO_ROOT, TESTS_DIR

FORBIDDEN_FIXTURE_NAMES = frozenset({"slide_panel.html", "instant_panel.html", "fixture_spec.json"})


def _load_skills_manifest() -> dict[str, dict[str, Any]]:
    manifest = read_json(os.path.join(CORE_DIR, "skill_manifest.json"))
    return dict(manifest["skills"])


class SkillSlicingTests(unittest.TestCase):
    def test_top_level_scripts_match_manifest(self) -> None:
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                with self.subTest(platform=platform, skill=skill_name):
                    scripts_root = os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "scripts")
                    expected_top = sorted(s for s in spec["scripts"] if "/" not in s)
                    actual_top = sorted(
                        fn
                        for fn in os.listdir(scripts_root)
                        if os.path.isfile(os.path.join(scripts_root, fn)) and not fn.startswith(".")
                    )
                    self.assertEqual(actual_top, expected_top)
                    for nested in (s for s in spec["scripts"] if "/" in s):
                        self.assertTrue(
                            os.path.isfile(os.path.join(scripts_root, nested)),
                            f"Missing nested manifest script {nested} in {platform}/{skill_name}",
                        )

    def test_autorefine_flat_modules_and_templates_match_manifest(self) -> None:
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                with self.subTest(platform=platform, skill=skill_name):
                    ar_root = os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "scripts", "_autorefine")
                    expected_py = sorted(["__init__.py", *(f"{m}.py" for m in spec["modules"])])
                    actual_py = sorted(
                        fn
                        for fn in os.listdir(ar_root)
                        if fn.endswith(".py") and os.path.isfile(os.path.join(ar_root, fn))
                    )
                    self.assertEqual(actual_py, expected_py)
                    actual_dirs = sorted(
                        d
                        for d in os.listdir(ar_root)
                        if os.path.isdir(os.path.join(ar_root, d)) and d != "__pycache__"
                    )
                    expected_dirs = ["templates"] if spec.get("include_templates") else []
                    self.assertEqual(actual_dirs, expected_dirs)

    def test_references_match_manifest(self) -> None:
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                with self.subTest(platform=platform, skill=skill_name):
                    refs_root = os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "references")
                    expected_refs = list(spec["references"])
                    actual_refs = sorted(
                        fn
                        for fn in os.listdir(refs_root)
                        if os.path.isfile(os.path.join(refs_root, fn)) and not fn.startswith(".")
                    )
                    self.assertEqual(actual_refs, sorted(expected_refs))

    def test_probes_are_included_only_when_declared(self) -> None:
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                with self.subTest(platform=platform, skill=skill_name):
                    has_probes = os.path.isdir(os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "probes"))
                    self.assertEqual(has_probes, bool(spec.get("include_probes")))

    def test_plugins_ship_zero_test_fixtures(self) -> None:
        fixture_names = set(FORBIDDEN_FIXTURE_NAMES)
        fixtures_dir = os.path.join(TESTS_DIR, "fixtures")
        if os.path.isdir(fixtures_dir):
            for _, _, filenames in os.walk(fixtures_dir):
                fixture_names.update(fn for fn in filenames if not fn.startswith("."))

        shipped_fixtures: list[str] = []
        for dirpath, _, filenames in os.walk(PLUGINS_DIR):
            for fn in filenames:
                if fn in fixture_names or "fixtures" in dirpath.split(os.sep):
                    shipped_fixtures.append(os.path.relpath(os.path.join(dirpath, fn), REPO_ROOT))

        self.assertEqual(shipped_fixtures, [], f"Test fixtures leaked into plugins/: {shipped_fixtures}")

    def test_packaged_autorefine_runs_help_and_work_queue_without_pythonpath(self) -> None:
        clean_env = {"PATH": os.environ["PATH"]}
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                cli_path = os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "scripts", "autorefine.py")
                with self.subTest(platform=platform, skill=skill_name, check="root-help"):
                    proc = subprocess.run(
                        [sys.executable, cli_path, "--help"],
                        env=clean_env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                if "work_queue" in spec["modules"]:
                    with self.subTest(platform=platform, skill=skill_name, check="work-queue-help"):
                        proc_wq = subprocess.run(
                            [sys.executable, cli_path, "work-queue", "--help"],
                            env=clean_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(proc_wq.returncode, 0, proc_wq.stderr)

        # Verify an actual packaged `autorefine.py work-queue run` executes end-to-end without PYTHONPATH.
        queue_root = make_temp_dir(self)
        packaged_cli = os.path.join(
            PLUGINS_DIR, PLATFORMS[0], "skills", "ui-capture", "scripts", "autorefine.py"
        )
        run_env = {"PATH": os.environ["PATH"], "AUTO_REFINE_QUEUE_ROOT": queue_root}
        run_proc = subprocess.run(
            [
                sys.executable, packaged_cli, "work-queue", "run",
                "--label", "packaged-smoke", "--",
                sys.executable, "-c", "print('PACKAGED_OK')",
            ],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
        self.assertIn("PACKAGED_OK", run_proc.stdout)

    def test_sliced_cli_advertises_and_dispatches_only_installed_module_commands(self) -> None:
        clean_env = {"PATH": os.environ["PATH"]}
        group_to_module = {
            "session": "session",
            "behaviors": "ledgers",
            "defects": "ledgers",
            "exploration-map": "exploration_map",
            "capture": "capture",
            "audit": "audit",
            "report": "report",
            "work-queue": "work_queue",
        }

        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                cli_path = os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "scripts", "autorefine.py")
                installed = set(spec["modules"])
                expected_groups = [grp for grp, mod in group_to_module.items() if mod in installed]
                omitted_groups = [grp for grp, mod in group_to_module.items() if mod not in installed]

                help_proc = subprocess.run(
                    [sys.executable, cli_path, "--help"],
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
                for grp in expected_groups:
                    with self.subTest(platform=platform, skill=skill_name, advertised=grp):
                        self.assertIn(grp, help_proc.stdout)
                        sub_help = subprocess.run(
                            [sys.executable, cli_path, grp, "--help"],
                            env=clean_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(sub_help.returncode, 0, sub_help.stderr)

                for grp in omitted_groups:
                    with self.subTest(platform=platform, skill=skill_name, omitted=grp):
                        self.assertNotIn(f"  {grp}", help_proc.stdout)
                        omitted_proc = subprocess.run(
                            [sys.executable, cli_path, grp, "--help"],
                            env=clean_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(
                            omitted_proc.returncode,
                            2,
                            f"Expected exit 2 for omitted group '{grp}' in {platform}/{skill_name}; "
                            f"got {omitted_proc.returncode}: {omitted_proc.stderr}",
                        )
                        self.assertNotIn("ModuleNotFoundError", omitted_proc.stderr)
                        self.assertNotIn("Traceback", omitted_proc.stderr)

                if "session" in installed and "report" not in installed:
                    with self.subTest(platform=platform, skill=skill_name, omitted="session finalize"):
                        sess_help = subprocess.run(
                            [sys.executable, cli_path, "session", "--help"],
                            env=clean_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(sess_help.returncode, 0, sess_help.stderr)
                        self.assertNotIn("finalize", sess_help.stdout)
                        fin_proc = subprocess.run(
                            [sys.executable, cli_path, "session", "finalize", "--help"],
                            env=clean_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(fin_proc.returncode, 2, fin_proc.stderr)
                        self.assertNotIn("ModuleNotFoundError", fin_proc.stderr)


if __name__ == "__main__":
    unittest.main()
