"""External CLI characterization tests for iOS and macOS probe scripts."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.files import read_json, write_json, write_text
from tests.support.processes import run_cli, run_cli_json


class ProbeSubsystemContractTests(unittest.TestCase):
    def test_ios_and_macos_init_session_allocate_sequential_runs(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        runs_root = os.path.join(tmp, "runs")

        ios_first = run_cli_json(
            "record_ios_probe.py",
            "init-session",
            "--runs-root",
            runs_root,
            "--task",
            "sheet-open",
            "--product",
            "DemoApp",
            "--platform",
            "ios",
            "--device",
            "iPhone 16 Pro",
        )
        self.assertEqual(ios_first["run_index"], 1)
        self.assertTrue(os.path.isfile(os.path.join(ios_first["run_dir"], "run_manifest.json")))

        ios_second = run_cli_json(
            "record_ios_probe.py",
            "init-session",
            "--session-dir",
            ios_first["session_dir"],
            "--task",
            "sheet-open",
            "--product",
            "DemoApp",
            "--platform",
            "ios",
        )
        self.assertEqual(ios_second["run_index"], 2)
        self.assertEqual(ios_second["session_dir"], ios_first["session_dir"])

        mac_first = run_cli_json(
            "record_macos_probe.py",
            "init-session",
            "--runs-root",
            runs_root,
            "--task",
            "toolbar-check",
            "--product",
            "MacDemo",
            "--platform",
            "macos",
        )
        self.assertEqual(mac_first["run_index"], 1)
        self.assertEqual(mac_first["platform"], "macos")

    def test_macos_env_config_persists_isolated_targets_and_vm_decline(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        cfg_path = os.path.join(tmp, "macos-env.json")

        saved = run_cli_json(
            "record_macos_probe.py",
            "env-config",
            "--config",
            cfg_path,
            "--mode",
            "isolated-vm",
            "--provider",
            "tart",
            "--target",
            "pilot-macos27",
            "--os-version",
            "macos27",
            "--doctor-status",
            "ready",
        )
        self.assertEqual(saved["macos_execution_mode"], "isolated-vm")
        self.assertEqual(saved["os_version"], "macos27")
        self.assertTrue(os.path.isfile(cfg_path))

        shown = run_cli_json("record_macos_probe.py", "env-config", "--config", cfg_path, "--show")
        self.assertEqual(shown["config"]["macos_execution_mode"], "isolated-vm")
        self.assertIn("targets", shown["config"])

        declined = run_cli_json(
            "record_macos_probe.py",
            "env-config",
            "--config",
            cfg_path,
            "--decline-vm",
        )
        self.assertTrue(declined["declined_vm_recommendation"])

        cleared = run_cli_json(
            "record_macos_probe.py",
            "env-config",
            "--config",
            cfg_path,
            "--clear-vm-decline",
        )
        self.assertFalse(cleared["declined_vm_recommendation"])

    def test_macos_uninstall_dry_run_preserves_files_and_missing_recorder_fails_doctor(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        fake_app = os.path.join(tmp, "AutoRefineMacRecorder.app")
        os.makedirs(fake_app, exist_ok=True)
        write_text(os.path.join(fake_app, "marker"), "keep")

        dry = run_cli_json(
            "record_macos_probe.py",
            "uninstall-recorder",
            "--app-path",
            fake_app,
            "--cache-dir",
            os.path.join(tmp, "cache"),
            "--dry-run",
        )
        self.assertTrue(dry["dry_run"])
        self.assertTrue(os.path.exists(os.path.join(fake_app, "marker")))

        missing_app = os.path.join(tmp, "DoesNotExist.app")
        doc_proc = run_cli("record_macos_probe.py", "doctor", "--recorder-app", missing_app)
        self.assertNotEqual(doc_proc.returncode, 0)
        payload = read_json(write_json(os.path.join(tmp, "doc.json"), {}))
        self.assertIsInstance(payload, dict)
        self.assertIn('"status"', doc_proc.stdout)

    def test_macos_install_recorder_rejects_mismatched_sha256(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        archive = os.path.join(tmp, "fake.zip")
        write_text(archive, "not a real archive")
        proc = run_cli(
            "record_macos_probe.py",
            "install-recorder",
            "--from-archive",
            archive,
            "--sha256",
            "0" * 64,
            "--app-path",
            os.path.join(tmp, "Out.app"),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("SHA-256", proc.stderr + proc.stdout)


if __name__ == "__main__":
    unittest.main()
