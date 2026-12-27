"""Tests for iOS keyboard instrumentation and native probe compilation."""

from __future__ import annotations

import os
import shutil
import unittest

from _autorefine.capture import build_ios_probe, build_macos_probe
from tests.support.files import make_temp_dir, read_text, write_text
from tests.support.paths import PROBES_DIR


class IosProbeTests(unittest.TestCase):
    def test_probe_reports_keyboard_presses(self) -> None:
        probe_src = read_text(os.path.join(PROBES_DIR, "ios", "AutoRefineContinuityProbe.m"))
        self.assertIn("UIEventTypePresses", probe_src)
        self.assertIn('@"keyboard"', probe_src)

        if shutil.which("xcrun"):
            tmp = make_temp_dir(self)
            out_dylib = os.path.join(tmp, "AutoRefineContinuityProbe.dylib")
            res = build_ios_probe(out_path=out_dylib, sdk="iphonesimulator", arch="arm64")
            self.assertTrue(os.path.isfile(res["dylib_path"]))
            self.assertFalse(res["cached"])


@unittest.skipUnless(shutil.which("xcrun"), "Requires Xcode")
class NativeProbeCacheTests(unittest.TestCase):
    def test_changing_only_a_shared_header_rebuilds_the_probe(self) -> None:
        for platform, build in (("ios", build_ios_probe), ("macos", build_macos_probe)):
            with self.subTest(platform=platform):
                tmp = make_temp_dir(self)
                probes = os.path.join(tmp, "probes")
                source = write_text(
                    os.path.join(probes, platform, "Probe.m"),
                    '#import "../Shared.h"\nconst char *probe_value(void) { return PROBE_VALUE; }\n',
                )
                header = write_text(os.path.join(probes, "Shared.h"), '#define PROBE_VALUE "header-v1"\n')
                output = os.path.join(tmp, "probe.dylib")
                self.assertFalse(build(source_path=source, out_path=output)["cached"])
                self.assertTrue(build(source_path=source, out_path=output)["cached"])

                write_text(header, '#define PROBE_VALUE "header-v2"\n')
                self.assertFalse(build(source_path=source, out_path=output)["cached"])
                with open(output, "rb") as dylib:
                    self.assertIn(b"header-v2", dylib.read())

    def test_standalone_source_override_builds_and_caches_without_shared_headers(self) -> None:
        tmp = make_temp_dir(self)
        source = write_text(os.path.join(tmp, "Custom.m"), "int custom(void) { return 1; }\n")
        output = os.path.join(tmp, "custom.dylib")
        self.assertFalse(build_ios_probe(source_path=source, out_path=output)["cached"])
        self.assertTrue(build_ios_probe(source_path=source, out_path=output)["cached"])
