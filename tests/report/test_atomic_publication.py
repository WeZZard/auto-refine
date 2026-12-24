"""Unit tests for atomic report publication and non-mutating round reconstruction."""

from __future__ import annotations

import copy
import os
import unittest
from unittest import mock

from _autorefine.report import build_report
from _autorefine.report import builder as report_builder_mod
from _autorefine.report.builder import ReportBuilder
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir


class ReportAtomicPublicationTests(unittest.TestCase):
    def test_failed_html_or_markdown_render_preserves_existing_report_without_temp_files(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", destination_name="AtomicDemo", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))

        initial = build_report(session_dir=sdir)
        report_dir = os.path.dirname(initial["index_html"])
        with open(initial["index_html"], "rb") as fh:
            orig_html = fh.read()
        with open(initial["summary_md"], "rb") as fh:
            orig_md = fh.read()
        with open(initial["manifest_json"], "rb") as fh:
            orig_manifest = fh.read()
        self.assertGreater(len(orig_html), 0)
        self.assertGreater(len(orig_md), 0)

        # Case 1: template reading fails while rendering HTML.
        with mock.patch.object(report_builder_mod, "_read_template", side_effect=RuntimeError("template missing")):
            with self.assertRaisesRegex(RuntimeError, "template missing"):
                build_report(session_dir=sdir)

        with open(initial["index_html"], "rb") as fh:
            self.assertEqual(fh.read(), orig_html)
        with open(initial["summary_md"], "rb") as fh:
            self.assertEqual(fh.read(), orig_md)
        with open(initial["manifest_json"], "rb") as fh:
            self.assertEqual(fh.read(), orig_manifest)
        self.assertFalse([f for f in os.listdir(report_dir) if f.endswith(".tmp")])

        # Case 2: Markdown summary rendering fails after HTML succeeds.
        with mock.patch.object(
            ReportBuilder, "render_summary_markdown", side_effect=RuntimeError("markdown render failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "markdown render failed"):
                build_report(session_dir=sdir)

        with open(initial["index_html"], "rb") as fh:
            self.assertEqual(fh.read(), orig_html)
        with open(initial["summary_md"], "rb") as fh:
            self.assertEqual(fh.read(), orig_md)
        with open(initial["manifest_json"], "rb") as fh:
            self.assertEqual(fh.read(), orig_manifest)
        self.assertFalse([f for f in os.listdir(report_dir) if f.endswith(".tmp")])

    def test_reconstruct_rounds_does_not_mutate_caller_packaged_paths_in_place(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", destination_name="RoundDemo", destination_platform="macOS")

        packaged_paths = [
            {
                "path_id": "e0",
                "title": "Launch Home",
                "status": "passed",
                "defects": [
                    {
                        "defect_id": "d1",
                        "title": "Header spacing",
                        "category": "static",
                        "status": "fixed",
                        "round_id": "round_01",
                    }
                ],
            }
        ]
        snapshot_before = copy.deepcopy(packaged_paths)
        raw_map = {
            "rounds": [{"round_id": "round_01", "wave": 1, "status": "pass", "path_ids": ["e0"]}],
            "paths": [
                {
                    "path_id": "e0",
                    "defects": [{"defect_id": "d1", "round_id": "round_01"}],
                }
            ],
        }

        rounds, explicit = ReportBuilder.reconstruct_rounds(sdir, raw_map, packaged_paths)
        self.assertTrue(explicit)
        self.assertEqual(len(rounds), 1)
        self.assertEqual(packaged_paths, snapshot_before)


if __name__ == "__main__":
    unittest.main()
