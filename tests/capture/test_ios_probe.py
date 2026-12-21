"""Unit tests for iOS continuity probe keyboard instrumentation and compilation."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from _autorefine.capture.ios_probe_build import build_ios_probe
from tests.support.files import read_text
from tests.support.paths import PROBES_DIR


class IosProbeTests(unittest.TestCase):
    def test_probe_reports_keyboard_presses(self) -> None:
        probe_src = read_text(os.path.join(PROBES_DIR, "ios", "AutoRefineContinuityProbe.m"))
        self.assertIn("UIEventTypePresses", probe_src)
        self.assertIn('@"keyboard"', probe_src)

        if shutil.which("xcrun"):
            tmp = self.enterContext(tempfile.TemporaryDirectory())
            out_dylib = os.path.join(tmp, "AutoRefineContinuityProbe.dylib")
            res = build_ios_probe(out_path=out_dylib, sdk="iphonesimulator", arch="arm64")
            self.assertTrue(os.path.isfile(res["dylib_path"]))
            self.assertFalse(res["cached"])
