"""App identity must agree at recording, input verification and frame slicing."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from _autorefine.capture import ProbeToolchain
from _autorefine.slicer import VideoFrameTable, check_input_events, prepare_audit_jobs
from tests.support.files import make_temp_dir, read_json, write_json, write_jsonl, write_text


class ProbeIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.run = make_temp_dir(self)
        self.probe = write_text(os.path.join(self.run, "probe.dylib"), "fixture")
        self.ctx = ProbeToolchain.preflight_case_workspace(
            self.run, "search", ["Notes"], self.probe, False, self.fail, app_bundle_id="example.Notes",
        )
        self.app = {"type": "probe_init", "bundle_id": "example.Notes", "process": "Notes", "media_time": 10.0}
        self.runner = {**self.app, "bundle_id": "example.Tests", "process": "TestRunner"}
        self.window = {"type": "window_end", "window_id": 1, "start_media_time": 10.2,
                       "end_media_time": 10.6, "reasons": ["keyboard"]}
        self.log = self.ctx["probe_log_path"]
        self.inputs = os.path.join(self.ctx["case_dir"], "input_events.jsonl")
        self.manifest = os.path.join(self.run, "run_manifest.json")

    def record(self, *events: dict) -> dict:
        ProbeToolchain.reset_case_artifacts(self.ctx)
        write_text(self.ctx["video_path"], "video")
        write_jsonl(self.log, list(events))
        write_jsonl(self.inputs, [{"class": "keys", "t": 10.3, "path": "hardware", "target": "T", "result": "ok"}])
        return ProbeToolchain.finalize_case_recording(
            ctx=self.ctx, platform="macos", udid="native-sck", cmd_rc=0, probe_active=True, probe_mode="harness",
            probe_err_hint="", empty_video_detail="", rec_meta_fields={"record_start_media_time": 10.0},
        )

    def test_only_the_expected_app_can_supply_probe_timing(self) -> None:
        for events in (
            [], [self.window], [self.window, self.app], [{"type": "probe_init"}],
            [{**self.app, "process": " "}], [{**self.app, "bundle_id": None}],
            [self.runner], [self.runner, self.app], [self.app, self.window, self.runner],
            [self.app, self.app], [self.app, {**self.app, "process": "Helper"}],
            [self.app, {**self.window, "process": "Helper"}], [self.app, {**self.window, "bundle_id": "example.Tests"}],
        ):
            with self.subTest(events=events):
                with self.assertRaisesRegex(RuntimeError, "Cannot verify probe"):
                    self.record(*events)
                self.assertFalse(os.path.exists(self.ctx["meta_path"]))
                self.assertFalse(os.path.exists(self.manifest))

    def test_failed_recapture_invalidates_prior_verification_until_a_fresh_recording(self) -> None:
        self.record(self.app, self.window)
        self.assertTrue(check_input_events(self.inputs, run_dir=self.run, case_id="search")["ok"])
        with self.assertRaisesRegex(RuntimeError, "example.Tests"):
            self.record(self.runner, self.window)
        case = read_json(self.manifest)["cases"][0]
        self.assertEqual(case["failure_reason"], "probe_identity_unverified")
        self.assertFalse(case["integrity_verified"])
        self.record(self.app, self.window)
        self.assertTrue(check_input_events(self.inputs, run_dir=self.run, case_id="search")["ok"])
        self.assertTrue(read_json(self.manifest)["cases"][0]["integrity_verified"])

    def test_recorded_identity_is_rechecked_when_a_log_changes_or_disappears(self) -> None:
        self.record(self.app, self.window)
        meta = read_json(self.ctx["meta_path"])
        self.assertEqual((meta["app_bundle_id"], meta["probe_process"]), ("example.Notes", "Notes"))
        table = VideoFrameTable([{"index": i, "pts_sec": i / 10} for i in range(11)])
        with mock.patch.object(VideoFrameTable, "from_video", return_value=table):
            for events in ([self.runner, self.window], [self.app, self.window, self.runner],
                           [{**self.app, "process": "Helper"}, self.window], None):
                with self.subTest(events=events):
                    if events is None:
                        os.remove(self.log)
                    else:
                        write_jsonl(self.log, events)
                    result = check_input_events(self.inputs, run_dir=self.run, case_id="search", update_manifest=False)
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["failure_reason"], "probe_identity_unverified")
                    self.assertIn("probe", result["violations"][0])
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        prepare_audit_jobs(self.run, skip_extract=True)
                    self.assertFalse(os.path.exists(os.path.join(self.run, "audit_plan.json")))

    def test_manifest_and_recording_metadata_must_agree_on_the_probe(self) -> None:
        self.record(self.app, self.window)
        table = VideoFrameTable([{"index": 0, "pts_sec": 0.0}])
        for field in ("probe_log", "app_bundle_id", "probe_process", "probe_enabled"):
            with self.subTest(field=field), mock.patch.object(VideoFrameTable, "from_video", return_value=table):
                path = self.manifest if field == "probe_log" else self.ctx["meta_path"]
                data = read_json(path)
                target = data["cases"][0] if field == "probe_log" else data
                target[field] = False if field == "probe_enabled" else None
                write_json(path, data)
                result = check_input_events(self.inputs, run_dir=self.run, case_id="search", update_manifest=False)
                self.assertEqual(result["failure_reason"], "probe_identity_unverified")
                with self.assertRaises(ValueError):
                    prepare_audit_jobs(self.run, skip_extract=True)
                self.record(self.app, self.window)

    def test_standalone_probe_requires_independent_identity_and_cannot_override_a_case(self) -> None:
        self.record(self.app, self.window)
        self.assertFalse(check_input_events(self.inputs, self.log)["ok"])
        self.assertTrue(check_input_events(self.inputs, self.log, app_bundle_id="example.Notes")["ok"])
        other = write_jsonl(os.path.join(self.run, "other.jsonl"), [self.app, self.window])
        for options in ({"app_bundle_id": "example.Tests"}, {"probe_jsonl_path": other}):
            with self.subTest(options=options):
                result = check_input_events(self.inputs, run_dir=self.run, case_id="search", **options)
                self.assertFalse(result["ok"])
                self.assertFalse(read_json(self.manifest)["cases"][0]["integrity_verified"])

    def test_disabled_probe_does_not_require_identity_or_build_a_probe(self) -> None:
        ctx = ProbeToolchain.preflight_case_workspace(
            self.run, "visual", ["Notes"], None, True, self.fail, probe_mode="off",
        )
        self.assertIsNone(ctx["resolved_dylib"])
        with self.assertRaisesRegex(ValueError, "--app-bundle-id"):
            ProbeToolchain.preflight_case_workspace(self.run, "interactive", ["Notes"], self.probe, False, self.fail)
        with self.assertRaisesRegex(ValueError, "--app-bundle-id"):
            ProbeToolchain.preflight_case_workspace(self.run, "interactive", ["Notes"], None, True, self.fail)
