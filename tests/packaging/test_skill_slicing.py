"""Tests for manifest-driven per-skill slicing and standalone entrypoint imports."""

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

    def test_autorefine_subpackages_match_manifest_plus_cli(self) -> None:
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                with self.subTest(platform=platform, skill=skill_name):
                    ar_root = os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "scripts", "_autorefine")
                    expected_pkgs = sorted([*spec["packages"], "cli"])
                    actual_pkgs = sorted(
                        d
                        for d in os.listdir(ar_root)
                        if os.path.isdir(os.path.join(ar_root, d)) and d != "__pycache__"
                    )
                    self.assertEqual(actual_pkgs, expected_pkgs)

    def test_cli_subpackage_matches_manifest_python_entrypoints(self) -> None:
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                with self.subTest(platform=platform, skill=skill_name):
                    cli_root = os.path.join(
                        PLUGINS_DIR,
                        platform,
                        "skills",
                        skill_name,
                        "scripts",
                        "_autorefine",
                        "cli",
                    )
                    expected_cli = sorted(
                        ["__init__.py", *(s for s in spec["scripts"] if "/" not in s and s.endswith(".py"))]
                    )
                    actual_cli = sorted(
                        fn
                        for fn in os.listdir(cli_root)
                        if os.path.isfile(os.path.join(cli_root, fn)) and not fn.startswith(".")
                    )
                    self.assertEqual(actual_cli, expected_cli)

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

    def test_generated_entrypoints_run_help_without_pythonpath(self) -> None:
        clean_env = {"PATH": os.environ["PATH"]}
        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                scripts_root = os.path.join(PLUGINS_DIR, platform, "skills", skill_name, "scripts")
                py_entrypoints = sorted(s for s in spec["scripts"] if "/" not in s and s.endswith(".py"))
                for script_name in py_entrypoints:
                    with self.subTest(platform=platform, skill=skill_name, script=script_name):
                        proc = subprocess.run(
                            [sys.executable, os.path.join(scripts_root, script_name), "--help"],
                            env=clean_env,
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        self.assertEqual(
                            proc.returncode,
                            0,
                            f"{platform}/{skill_name}/scripts/{script_name} --help failed:\n{proc.stderr}",
                        )

    def test_packaged_internal_work_queue_bootstraps_without_pythonpath(self) -> None:
        clean_env = {"PATH": os.environ["PATH"]}

        for platform in PLATFORMS:
            for skill_name, spec in _load_skills_manifest().items():
                if "capture" not in spec["packages"]:
                    continue
                internal_wq = os.path.join(
                    PLUGINS_DIR,
                    platform,
                    "skills",
                    skill_name,
                    "scripts",
                    "_autorefine",
                    "capture",
                    "work_queue.py",
                )
                self.assertTrue(os.path.isfile(internal_wq), f"Missing internal work_queue.py at {internal_wq}")
                with self.subTest(platform=platform, skill=skill_name):
                    proc = subprocess.run(
                        [sys.executable, internal_wq],
                        env=clean_env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        proc.returncode,
                        2,
                        f"{platform}/{skill_name} work_queue.py failed bootstrap:\n{proc.stderr}",
                    )
                    self.assertNotIn("ModuleNotFoundError", proc.stderr)

        # Verify an actual packaged work_queue.py CLI run executes end-to-end without PYTHONPATH.
        queue_root = make_temp_dir(self)
        first_platform = PLATFORMS[0]
        packaged_wq = os.path.join(
            PLUGINS_DIR, first_platform, "skills", "ui-capture", "scripts", "work_queue.py"
        )
        run_env = {"PATH": os.environ["PATH"], "AUTO_REFINE_QUEUE_ROOT": queue_root}
        run_proc = subprocess.run(
            [sys.executable, packaged_wq, "run", "--label", "packaged-smoke", "--", sys.executable, "-c", "print('PACKAGED_OK')"],
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
        self.assertIn("PACKAGED_OK", run_proc.stdout)


if __name__ == "__main__":
    unittest.main()
