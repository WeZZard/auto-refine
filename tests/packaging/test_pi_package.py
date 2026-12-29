"""Pi package discovery from a repository checkout or the standalone bundle."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import unittest

from tests.support.files import make_temp_dir, read_json, read_text, write_json
from tests.support.paths import CORE_DIR, PLUGINS_DIR, REPO_ROOT

PI_DIR = os.path.join(PLUGINS_DIR, "pi")


class PiPackageTests(unittest.TestCase):
    def test_both_manifests_expose_only_the_generated_pi_skills(self) -> None:
        meta = read_json(os.path.join(CORE_DIR, "plugin.meta.json"))
        package = read_json(os.path.join(PI_DIR, "package.json"))
        checkout = read_json(os.path.join(REPO_ROOT, "package.json"))
        self.assertTrue(checkout["private"])
        self.assertIn("pi-package", package["keywords"])
        self.assertEqual(read_text(os.path.join(PI_DIR, "LICENSE")), read_text(os.path.join(REPO_ROOT, "LICENSE")))
        for root, manifest in ((REPO_ROOT, checkout), (PI_DIR, package)):
            with self.subTest(root=root):
                self.assertEqual(manifest["name"], meta["name"])
                self.assertEqual(manifest["version"], meta["version"])
                self.assertEqual(set(manifest["pi"]), {"skills"})
                (relative,) = manifest["pi"]["skills"]
                self.assertFalse(os.path.isabs(relative))
                self.assertTrue(os.path.samefile(os.path.join(root, relative), os.path.join(PI_DIR, "skills")))

    @unittest.skipUnless(shutil.which("pi"), "Pi CLI is unavailable")
    def test_pi_registers_each_skill_once_from_either_package_root(self) -> None:
        skills = read_json(os.path.join(CORE_DIR, "skill_manifest.json"))["skills"]
        expected = {
            f"skill:{name}": os.path.realpath(os.path.join(PI_DIR, "skills", name, "SKILL.md"))
            for name in skills
        }
        for root in (REPO_ROOT, PI_DIR):
            with self.subTest(root=root):
                home = make_temp_dir(self)
                agent = os.path.join(home, "agent")
                write_json(os.path.join(agent, "settings.json"), {"packages": [root]})
                # Ask only for command metadata. No model, credentials or user settings are needed.
                proc = subprocess.run(
                    ["pi", "--mode", "rpc", "--no-session"],
                    cwd=home, env={"PATH": os.environ["PATH"], "HOME": home, "PI_CODING_AGENT_DIR": agent, "PI_OFFLINE": "1"},
                    input='{"type":"get_commands"}\n', capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
                (reply,) = [row for row in replies if row.get("command") == "get_commands"]
                self.assertTrue(reply["success"], reply)
                commands = [item for item in reply["data"]["commands"] if item["source"] == "skill"]
                self.assertCountEqual([item["name"] for item in commands], expected)
                for item in commands:
                    self.assertEqual(os.path.realpath(item["sourceInfo"]["path"]), expected[item["name"]])
