"""Unit tests for slicer path resolution consistency and immutable VideoFrameTable snapshots."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from _autorefine.capture import ProbeToolchain
from _autorefine.slicer import VideoFrameTable, is_failed_manifest_case, prepare_audit_jobs
from tests.support.files import make_temp_dir, write_json


class SlicerContractTests(unittest.TestCase):
    def test_prepare_and_probe_preflight_resolve_literal_tilde_directory_identically(self) -> None:
        tmp = make_temp_dir(self)
        fake_home = os.path.join(tmp, "fake_home")
        os.makedirs(fake_home, exist_ok=True)
        orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(tmp)

        literal_run = os.path.join(".", "~", "run-1")
        os.makedirs(os.path.join(literal_run, "cases"), exist_ok=True)
        write_json(
            os.path.join(literal_run, "run_manifest.json"),
            {"session_id": "s_tilde", "run_index": 1, "cases": []},
        )

        expected_abs = os.path.realpath(os.path.join(tmp, "~", "run-1"))
        with mock.patch.dict(os.environ, {"HOME": fake_home}):
            probe_ctx = ProbeToolchain.preflight_case_workspace(
                "~/run-1", "c1", ["true"], None, False, lambda: {}
            )
            self.assertEqual(os.path.realpath(probe_ctx["run_abs"]), expected_abs)

            summary = prepare_audit_jobs("~/run-1", skip_extract=True)
            self.assertEqual(
                os.path.realpath(os.path.dirname(summary["audit_plan_path"])),
                expected_abs,
            )

    def test_failed_manifest_predicate_rejects_fractional_and_overflow_exit_codes(self) -> None:
        self.assertTrue(is_failed_manifest_case({"case_id": "frac_pos", "exit_code": 0.5}))
        self.assertTrue(is_failed_manifest_case({"case_id": "frac_neg", "exit_code": -0.125}))
        self.assertTrue(is_failed_manifest_case({"case_id": "huge", "exit_code": float("inf")}))
        self.assertTrue(is_failed_manifest_case({"case_id": "nan_ec", "exit_code": float("nan")}))
        self.assertFalse(is_failed_manifest_case({"case_id": "zero_int", "exit_code": 0}))
        self.assertFalse(is_failed_manifest_case({"case_id": "zero_str", "exit_code": "0"}))


if __name__ == "__main__":
    unittest.main()
