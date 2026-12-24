"""Unit tests for atomic report publication and non-mutating round reconstruction."""

from __future__ import annotations

import copy
import os
import unittest
from unittest import mock

from _autorefine.ledgers import record_defect
from _autorefine.report import build_report
from _autorefine import report as report_builder_mod
from _autorefine.report import ReportBuilder
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json


class ReportAtomicPublicationTests(unittest.TestCase):
    def test_failed_html_or_markdown_render_preserves_existing_report_without_temp_files(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", destination_name="AtomicDemo", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        before_png = sb.png("media_src/before.png", color="red")
        after_png = sb.png("media_src/after.png", color="green")
        record_defect(
            sb.defects_path(sdir),
            defect_id="d1",
            title="Initial defect title",
            category="static",
            severity="high",
            status="fixed",
            round_id="r1",
            node_ids=["s0"],
            edge_ids=["e0"],
            before_frame=before_png,
            after_frame=after_png,
        )

        initial = build_report(session_dir=sdir)
        report_dir = os.path.join(sdir, "report")
        with open(initial["index_html"], "rb") as fh:
            orig_html = fh.read()
        with open(initial["summary_md"], "rb") as fh:
            orig_md = fh.read()
        with open(initial["manifest_json"], "rb") as fh:
            orig_manifest = fh.read()
        media_before_path = os.path.join(os.path.dirname(initial["index_html"]), "media", "e0", "d1", "before.png")
        with open(media_before_path, "rb") as fh:
            orig_media = fh.read()
        self.assertIn(b"Initial defect title", orig_md)

        # Mutate both defect title and source image before triggering rebuild failures so any partial overwrite is detectable.
        sb.png("media_src/before.png", color="blue")
        record_defect(sb.defects_path(sdir), defect_id="d1", title="Updated defect title during failed rebuild")

        # Case 1: template reading fails AFTER media packaging.
        with mock.patch.object(report_builder_mod, "_read_template", side_effect=RuntimeError("template missing")):
            with self.assertRaisesRegex(RuntimeError, "template missing"):
                build_report(session_dir=sdir)

        with open(initial["index_html"], "rb") as fh:
            self.assertEqual(fh.read(), orig_html)
        with open(initial["summary_md"], "rb") as fh:
            self.assertEqual(fh.read(), orig_md)
        with open(initial["manifest_json"], "rb") as fh:
            self.assertEqual(fh.read(), orig_manifest)
        with open(media_before_path, "rb") as fh:
            self.assertEqual(fh.read(), orig_media)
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
        with open(media_before_path, "rb") as fh:
            self.assertEqual(fh.read(), orig_media)
        self.assertFalse([f for f in os.listdir(report_dir) if f.endswith(".tmp")])

        # Case 3: os.replace fails on current.json commit (must preserve previous generation and clean up new dir).
        real_replace = os.replace
        failed = {"done": False}

        def _fail_current_pointer_replace(src: str, dst: str) -> None:
            if not failed["done"] and os.path.basename(dst) == "current.json":
                failed["done"] = True
                raise OSError("simulated current.json replace failure")
            real_replace(src, dst)

        with mock.patch("os.replace", side_effect=_fail_current_pointer_replace):
            with self.assertRaises(OSError):
                build_report(session_dir=sdir)

        self.assertTrue(failed["done"], "Fault injection must trigger on current.json os.replace commit")

        current_ptr = os.path.join(report_dir, "current.json")
        self.assertTrue(os.path.isfile(current_ptr))
        published = read_json(current_ptr)
        active_html = os.path.join(report_dir, published["index_html"])
        active_md = os.path.join(report_dir, published["summary_md"])
        with open(active_html, "rb") as fh:
            self.assertEqual(fh.read(), orig_html)
        with open(active_md, "rb") as fh:
            self.assertEqual(fh.read(), orig_md)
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

        enriched_paths, rounds, explicit = ReportBuilder.reconstruct_rounds_and_enrich(sdir, raw_map, packaged_paths)
        self.assertTrue(explicit)
        self.assertEqual(len(rounds), 1)
        self.assertEqual(packaged_paths, snapshot_before)
        self.assertEqual(enriched_paths[0]["defects"][0]["round_index"], 1)
        self.assertEqual(enriched_paths[0]["defects"][0]["round_label"], "Round 1")


if __name__ == "__main__":
    unittest.main()
