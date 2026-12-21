"""Unit tests for entrance source references and unmatched interactions in reports."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.map import record_baseline, upsert_unmatched_interaction
from _autorefine.report import build_report
from tests.support.builders import SessionBuilder
from tests.support.files import read_text


class ReportSourceAlignmentTests(unittest.TestCase):
    def test_report_shows_entrance_reference_and_unmatched(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.path("session")
        mpath = sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        src_first = sb.png("src_first.png", color="green")
        app_base = sb.png("app_base.png", color="blue")

        record_baseline(mpath, path_id="p1", overview_frame=app_base, source_frame=src_first)
        upsert_unmatched_interaction(
            mpath,
            pair_id="unbuilt_filter_popover",
            scenario_id="sc1",
            description="Open filter popover",
            source_action="Click Filter",
        )

        rep = build_report(session_dir=sdir)
        md_txt = read_text(rep["summary_md"])
        html_txt = read_text(rep["index_html"])
        self.assertIn("media/p1/source_reference.png", md_txt)
        self.assertTrue(os.path.isfile(os.path.join(sdir, "report", "media", "p1", "source_reference.png")))
        self.assertIn("unbuilt_filter_popover", html_txt)
        self.assertIn("unmatched_interactions", html_txt)
        self.assertIn("ar-entrance-src-ref", html_txt)
