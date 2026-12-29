"""External CLI characterization tests for iOS and macOS probe scripts."""

from __future__ import annotations

import io
import json
import os
import platform
import plistlib
import shutil
import stat
import subprocess
import sys
import unittest
from unittest import mock

from _autorefine import capture as capture_probe
from tests.support.files import make_temp_dir, read_json, read_text, write_bytes, write_json, write_jsonl, write_text
from tests.support.processes import run_cli, run_cli_json


class ProbeSubsystemContractTests(unittest.TestCase):
    def test_instrumented_capture_requires_an_independent_app_id_before_queueing(self) -> None:
        tmp = make_temp_dir(self)
        for target in ("ios", "macos"):
            with self.subTest(target=target), mock.patch.object(capture_probe, "ensure_queued") as queue, \
                    mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
                with self.assertRaises(SystemExit) as result:
                    capture_probe.cli_main([target, "record-case", "--run-dir", tmp, "--case-id", "search",
                                            "--auto-build-probe", "--", "test-command"])
                self.assertEqual(result.exception.code, 2)
                self.assertIn("--app-bundle-id", errors.getvalue())
                queue.assert_not_called()

    def test_simulator_direct_and_xcuitest_launches_verify_the_app_before_publishing(self) -> None:
        tmp = make_temp_dir(self)
        dylib = write_text(os.path.join(tmp, "probe.dylib"), "fixture")
        for mode, command in (("direct", ["xcrun", "simctl", "launch", "booted", "example.Notes"]),
                              ("xcuitest", ["xcodebuild", "test"])):
            def run_case(cmd, env, test_log, settle):
                self.assertEqual(cmd, command)
                self.assertNotIn("TEST_RUNNER_DYLD_INSERT_LIBRARIES", env)
                if mode == "direct":
                    self.assertEqual(env["SIMCTL_CHILD_DYLD_INSERT_LIBRARIES"], dylib)
                    self.assertEqual(env["SIMCTL_CHILD_AUTO_REFINE_PROBE_LOG"], env["AUTO_REFINE_PROBE_LOG"])
                else:
                    self.assertNotIn("SIMCTL_CHILD_DYLD_INSERT_LIBRARIES", env)
                    self.assertEqual(env["TEST_RUNNER_AUTO_REFINE_PROBE_DYLIB"], dylib)
                    self.assertEqual(env["TEST_RUNNER_AUTO_REFINE_PROBE_LOG"], env["AUTO_REFINE_PROBE_LOG"])
                write_text(os.path.join(env["AUTO_REFINE_CASE_DIR"], "video.mp4"), "video")
                write_jsonl(env["AUTO_REFINE_PROBE_LOG"], [
                    {"type": "probe_init", "bundle_id": "example.Notes", "process": "Notes"},
                ])
                return 0

            proc = mock.Mock(stderr=io.StringIO("Recording started\n"))
            proc.poll.return_value = None
            proc.wait.return_value = 0
            with (
                self.subTest(mode=mode),
                mock.patch.object(capture_probe, "ensure_queued"),
                mock.patch.object(capture_probe, "_run_cmd", return_value=(0, "", "")),
                mock.patch.object(capture_probe, "resolve_simulator_display_profile", return_value=None),
                mock.patch.object(capture_probe.time, "CLOCK_UPTIME_RAW", 0, create=True),
                mock.patch.object(capture_probe.subprocess, "Popen", return_value=proc),
                mock.patch.object(capture_probe.ProbeToolchain, "run_case_command", side_effect=run_case),
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                result = capture_probe.cli_main([
                    "ios", "record-case", "--run-dir", tmp, "--case-id", mode, "--app-bundle-id", "example.Notes",
                    "--probe-dylib", dylib, "--", *command,
                ])
                self.assertEqual(result, 0)
                meta = read_json(os.path.join(tmp, "cases", mode, "recording_meta.json"))
                self.assertEqual(meta["probe_mode"], mode)
                self.assertEqual((meta["app_bundle_id"], meta["probe_process"]), ("example.Notes", "Notes"))

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("xcrun"), "Requires macOS and Xcode")
    def test_macos_probe_reports_the_launched_app_for_direct_and_harness_modes(self) -> None:
        tmp = make_temp_dir(self)
        app = os.path.join(tmp, "Notes.app", "Contents")
        write_bytes(os.path.join(app, "Info.plist"), plistlib.dumps({
            "CFBundleIdentifier": "example.Notes", "CFBundleExecutable": "Notes", "CFBundlePackageType": "APPL",
        }))
        exe = os.path.join(app, "MacOS", "Notes")
        os.makedirs(os.path.dirname(exe))
        src = write_text(os.path.join(tmp, "main.c"), "int main(void) { return 0; }")
        subprocess.run(["xcrun", "--sdk", "macosx", "clang", src, "-o", exe], check=True)
        dylib = capture_probe.build_macos_probe(
            out_path=os.path.join(tmp, "probe.dylib"), arch=platform.machine(),
        )["dylib_path"]
        runner = capture_probe.MacosProbeRunner(tmp)
        for mode in ("direct", "harness"):
            with self.subTest(mode=mode):
                ctx = capture_probe.ProbeToolchain.preflight_case_workspace(
                    tmp, mode, [exe], dylib, False, self.fail, app_bundle_id="example.Notes", probe_mode=mode,
                )
                capture_probe.ProbeToolchain.reset_case_artifacts(ctx)
                env = runner._build_command_env(ctx, True, mode, None)
                if mode == "harness":
                    self.assertNotIn(dylib, env.get("DYLD_INSERT_LIBRARIES", ""))
                    env["DYLD_INSERT_LIBRARIES"] = env["AUTO_REFINE_PROBE_DYLIB"]
                subprocess.run([exe], env=env, timeout=10, check=True)
                event = json.loads(read_text(ctx["probe_log_path"]).splitlines()[0])
                self.assertEqual(event["type"], "probe_init")
                self.assertEqual((event["bundle_id"], event["process"]), ("example.Notes", "Notes"))
                self.assertEqual(event["platform"], "macos")
                self.assertGreater(event["media_time"], 0)

    def test_simulator_display_profile_matches_device_and_requires_usable_capabilities(self) -> None:
        tmp = make_temp_dir(self)
        # Serve fixture JSON for xcrun simctl list <devices|devicetypes> -j.
        stub = write_text(os.path.join(tmp, "xcrun"), '#!/bin/sh\nexec /bin/cat "$SIMULATOR_DEVICE_SET/$3.json"\n')
        os.chmod(stub, 0o700)
        write_json(os.path.join(tmp, "devices.json"), {"devices": {"iOS": [
            {"udid": "ABC", "state": "Shutdown", "deviceTypeIdentifier": "other"},
            {"udid": "DEF", "state": "Booted", "deviceTypeIdentifier": "phone"},
        ]}})
        write_json(os.path.join(tmp, "devicetypes.json"), {
            "devicetypes": [{"identifier": "phone", "bundlePath": tmp, "name": "Demo Phone"}],
        })
        screen = {
            "main-screen-width": 1000, "main-screen-height": 2000,
            "main-screen-pitch": 400, "main-screen-scale": 2,
        }
        capabilities = os.path.join(tmp, "Contents", "Resources", "capabilities.plist")
        write_bytes(capabilities, plistlib.dumps({"capabilities": {"ScreenDimensionsCapability": screen}}))

        with mock.patch.dict(os.environ, {"PATH": tmp, "HOME": tmp, "SIMULATOR_DEVICE_SET": tmp}):
            profile = capture_probe.resolve_simulator_display_profile("booted")
            self.assertIsNotNone(profile)
            self.assertEqual(profile["device_name"], "Demo Phone")
            self.assertEqual(profile["form_factor"], "phone")
            self.assertEqual(profile["physical_width_mm"], 63.5)
            self.assertEqual(profile["physical_height_mm"], 127.0)
            self.assertEqual(capture_probe.resolve_simulator_display_profile("def"), profile)
            self.assertIsNone(capture_probe.resolve_simulator_display_profile("ABC"))
            self.assertIsNone(capture_probe.resolve_simulator_display_profile("missing"))

            os.remove(capabilities)
            self.assertIsNone(capture_probe.resolve_simulator_display_profile("booted"))

    def test_ios_and_macos_init_session_allocate_sequential_runs(self) -> None:
        tmp = make_temp_dir(self)
        runs_root = os.path.join(tmp, "runs")

        ios_first = run_cli_json(
            "autorefine.py", "capture", "ios",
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
            "autorefine.py", "capture", "ios",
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
            "autorefine.py", "capture", "macos",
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

    def test_init_session_uses_project_settings_and_platform_device_defaults(self) -> None:
        tmp = make_temp_dir(self)
        for platform, config, device in (
            ("ios", {"app_name": "DemoApp", "platform": "ios"}, ""),
            ("macos", {"app_name": "MacDemo"}, "pilot-macos27"),
        ):
            with self.subTest(platform=platform):
                config_path = write_json(os.path.join(tmp, f"{platform}.json"), config)
                manifest = run_cli_json(
                    "autorefine.py", "capture", platform, "init-session",
                    "--runs-root", tmp, "--task", "sheet-open", "--project-config", config_path,
                )
                self.assertEqual(manifest["product"], config["app_name"])
                self.assertEqual(manifest["platform"], platform)
                self.assertEqual(manifest["device"], device)

    def test_empty_record_case_command_is_rejected_before_queueing(self) -> None:
        run_dir = make_temp_dir(self)
        for platform in ("ios", "macos"):
            with (
                self.subTest(platform=platform),
                mock.patch.object(capture_probe, "ensure_queued", side_effect=AssertionError("queued empty command")),
                mock.patch.object(capture_probe, f"record_{platform}_case", side_effect=AssertionError("started recording")),
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
            ):
                with self.assertRaises(SystemExit) as error:
                    capture_probe.cli_main([platform, "record-case", "--run-dir", run_dir, "--case-id", "c1", "--"])
                self.assertEqual(error.exception.code, 2)
                self.assertIn("command after", stderr.getvalue())

    def test_macos_env_config_persists_isolated_targets_and_vm_decline(self) -> None:
        tmp = make_temp_dir(self)
        cfg_path = os.path.join(tmp, "macos-env.json")

        saved = run_cli_json(
            "autorefine.py", "capture", "macos",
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

        shown = run_cli_json("autorefine.py", "capture", "macos", "env-config", "--config", cfg_path, "--show")
        self.assertEqual(shown["config"]["macos_execution_mode"], "isolated-vm")
        self.assertIn("targets", shown["config"])

        declined = run_cli_json(
            "autorefine.py", "capture", "macos",
            "env-config",
            "--config",
            cfg_path,
            "--decline-vm",
        )
        self.assertTrue(declined["declined_vm_recommendation"])

        cleared = run_cli_json(
            "autorefine.py", "capture", "macos",
            "env-config",
            "--config",
            cfg_path,
            "--clear-vm-decline",
        )
        self.assertFalse(cleared["declined_vm_recommendation"])

    def test_macos_uninstall_dry_run_preserves_files_and_missing_recorder_fails_doctor(self) -> None:
        tmp = make_temp_dir(self)
        fake_app = os.path.join(tmp, "AutoRefineMacRecorder.app")
        os.makedirs(fake_app, exist_ok=True)
        write_text(os.path.join(fake_app, "marker"), "keep")

        dry = run_cli_json(
            "autorefine.py", "capture", "macos",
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
        doc_proc = run_cli("autorefine.py", "capture", "macos", "doctor", "--recorder-app", missing_app)
        payload = json.loads(doc_proc.stdout)
        if os.path.exists(capture_probe.LEGACY_APPLICATIONS_APP_PATH):
            self.assertEqual(doc_proc.returncode, capture_probe.EXIT_DUPLICATE_LEGACY_APP)
            self.assertEqual(payload["status"], "duplicate_legacy_app")
            self.assertEqual(payload["exit_code"], capture_probe.EXIT_DUPLICATE_LEGACY_APP)
            with mock.patch.object(capture_probe, "LEGACY_APPLICATIONS_APP_PATH", os.path.join(tmp, "NoLegacy.app")):
                report = capture_probe.run_doctor(recorder_app=missing_app)
            self.assertEqual(report["status"], "recorder_missing")
            self.assertEqual(report["exit_code"], capture_probe.EXIT_RECORDER_MISSING)
        else:
            self.assertEqual(doc_proc.returncode, capture_probe.EXIT_RECORDER_MISSING)
            self.assertEqual(payload["status"], "recorder_missing")
            self.assertEqual(payload["exit_code"], capture_probe.EXIT_RECORDER_MISSING)

    def test_macos_install_recorder_rejects_mismatched_sha256(self) -> None:
        tmp = make_temp_dir(self)
        archive = os.path.join(tmp, "fake.zip")
        write_text(archive, "not a real archive")
        proc = run_cli(
            "autorefine.py", "capture", "macos",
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

    def test_failing_auto_build_probe_preserves_existing_case_artifacts(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        case_dir = os.path.join(run_dir, "cases", "c1")
        os.makedirs(case_dir, exist_ok=True)
        video_path = write_text(os.path.join(case_dir, "video.mp4"), "existing-video")
        meta_path = write_text(os.path.join(case_dir, "recording_meta.json"), '{"keep": true}\n')
        probe_path = write_text(os.path.join(case_dir, "probe.jsonl"), '{"type": "probe_init"}\n')

        bin_dir = os.path.join(tmp, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        xcrun_stub = write_text(os.path.join(bin_dir, "xcrun"), "#!/bin/sh\nexit 1\n")
        os.chmod(xcrun_stub, os.stat(xcrun_stub).st_mode | stat.S_IXUSR)

        with mock.patch.dict(
            os.environ,
            {"PATH": bin_dir, "AUTO_REFINE_QUEUE_ROOT": os.path.join(tmp, "queues")},
        ):
            ios_proc = run_cli(
                "autorefine.py", "capture", "ios",
                "record-case",
                "--run-dir",
                run_dir,
                "--case-id",
                "c1",
                "--app-bundle-id", "example.Notes",
                "--auto-build-probe",
                "--",
                "true",
            )
        self.assertNotEqual(ios_proc.returncode, 0)
        self.assertEqual(read_text(video_path), "existing-video")
        self.assertEqual(read_text(meta_path), '{"keep": true}\n')
        self.assertEqual(read_text(probe_path), '{"type": "probe_init"}\n')

        fake_rec = os.path.join(tmp, "Recorder.app")
        os.makedirs(os.path.join(fake_rec, "Contents", "MacOS"), exist_ok=True)
        write_text(os.path.join(fake_rec, "Contents", "MacOS", "AutoRefineMacRecorder"), "")
        with mock.patch.object(capture_probe, "has_screen_capture_permission", return_value=True), mock.patch.object(
            capture_probe, "build_macos_probe", side_effect=RuntimeError("probe compile failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "probe compile failed"):
                capture_probe.record_macos_case(
                    run_dir=run_dir,
                    case_id="c1",
                    command=["true"],
                    app_bundle_id="example.Notes",
                    auto_build_probe=True,
                    recorder_app=fake_rec,
                )
        self.assertEqual(read_text(video_path), "existing-video")
        self.assertEqual(read_text(meta_path), '{"keep": true}\n')
        self.assertEqual(read_text(probe_path), '{"type": "probe_init"}\n')

    def test_check_probe_compat_fails_closed_when_codesign_missing(self) -> None:
        tmp = make_temp_dir(self)
        target_app = os.path.join(tmp, "Target.app")
        os.makedirs(target_app, exist_ok=True)
        bin_dir = os.path.join(tmp, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        xcrun_stub = write_text(os.path.join(bin_dir, "xcrun"), "#!/bin/sh\necho /usr/bin/clang\n")
        os.chmod(xcrun_stub, os.stat(xcrun_stub).st_mode | stat.S_IXUSR)

        with mock.patch.dict(os.environ, {"PATH": bin_dir}):
            proc = run_cli("autorefine.py", "capture", "macos", "check-probe-compat", "--target-app", target_app)
        self.assertEqual(proc.returncode, capture_probe.EXIT_PROBE_COMPAT)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["compatible"])
        self.assertEqual(payload["recommended_fallback"], "--probe-mode off")
        self.assertTrue(payload["codesign_issues"])
        self.assertIn("codesign", payload["guidance"])

    def test_missing_explicit_probe_dylib_preserves_existing_case_artifacts(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        case_dir = os.path.join(run_dir, "cases", "c1")
        os.makedirs(case_dir, exist_ok=True)
        video_path = write_text(os.path.join(case_dir, "video.mp4"), "keep-video")
        meta_path = write_text(os.path.join(case_dir, "recording_meta.json"), '{"keep": true}\n')
        probe_path = write_text(os.path.join(case_dir, "probe.jsonl"), '{"type": "probe_init"}\n')
        missing_dylib = os.path.join(tmp, "does_not_exist.dylib")

        with mock.patch.dict(os.environ, {"AUTO_REFINE_QUEUE_ROOT": os.path.join(tmp, "queues")}):
            ios_proc = run_cli(
                "autorefine.py", "capture", "ios",
                "record-case",
                "--run-dir", run_dir,
                "--case-id", "c1",
                "--app-bundle-id", "example.Notes",
                "--probe-dylib", missing_dylib,
                "--", "true",
            )
        self.assertNotEqual(ios_proc.returncode, 0)
        self.assertEqual(read_text(video_path), "keep-video")
        self.assertEqual(read_text(meta_path), '{"keep": true}\n')
        self.assertEqual(read_text(probe_path), '{"type": "probe_init"}\n')

        fake_rec = os.path.join(tmp, "Recorder.app")
        os.makedirs(os.path.join(fake_rec, "Contents", "MacOS"), exist_ok=True)
        write_text(os.path.join(fake_rec, "Contents", "MacOS", "AutoRefineMacRecorder"), "")
        with mock.patch.object(capture_probe, "has_screen_capture_permission", return_value=True):
            with self.assertRaises(FileNotFoundError):
                capture_probe.record_macos_case(
                    run_dir=run_dir,
                    case_id="c1",
                    command=["true"],
                    app_bundle_id="example.Notes",
                    probe_dylib=missing_dylib,
                    recorder_app=fake_rec,
                )
        self.assertEqual(read_text(video_path), "keep-video")
        self.assertEqual(read_text(meta_path), '{"keep": true}\n')
        self.assertEqual(read_text(probe_path), '{"type": "probe_init"}\n')

    def test_empty_explicit_probe_dylib_is_rejected_before_resetting_case_artifacts(self) -> None:
        tmp = make_temp_dir(self)
        run_dir = os.path.join(tmp, "run-1")
        case_dir = os.path.join(run_dir, "cases", "c1")
        os.makedirs(case_dir, exist_ok=True)
        video_path = write_text(os.path.join(case_dir, "video.mp4"), "keep-empty-probe-video")
        meta_path = write_text(os.path.join(case_dir, "recording_meta.json"), '{"keep": true}\n')
        probe_path = write_text(os.path.join(case_dir, "probe.jsonl"), '{"type": "probe_init"}\n')

        with self.assertRaisesRegex(ValueError, "probe"):
            capture_probe.ProbeToolchain.preflight_case_workspace(
                run_dir, "c1", ["true"], "", False, lambda: {}, app_bundle_id="example.Notes",
            )
        with self.assertRaisesRegex(ValueError, "probe"):
            capture_probe.ProbeToolchain.preflight_case_workspace(
                run_dir, "c1", ["true"], "   ", False, lambda: {}, app_bundle_id="example.Notes",
            )

        self.assertEqual(read_text(video_path), "keep-empty-probe-video")
        self.assertEqual(read_text(meta_path), '{"keep": true}\n')
        self.assertEqual(read_text(probe_path), '{"type": "probe_init"}\n')


if __name__ == "__main__":
    unittest.main()
