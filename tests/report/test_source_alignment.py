"""Unit tests for v2 edge source captures, standalone defects, and committed baseline divergences in reports."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.map import record_edge_capture
from _autorefine.report import build_report
from _autorefine.session import record_baseline_divergence, resolve_baseline_path
from tests.support.builders import SessionBuilder
from tests.support.files import read_text


class ReportSourceAlignmentTests(unittest.TestCase):
    def test_report_shows_source_capture_defect_and_baseline_divergences(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        mpath = sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        src_first = sb.png("src_first.png", color="green")
        app_base = sb.png("app_base.png", color="blue")
        app_after = sb.png("app_after.png", color="green")

        record_edge_capture(mpath, edge_id="e0", slot="source_capture", capture=src_first)
        record_edge_capture(mpath, edge_id="e0", slot="initial_capture", capture=app_base)
        sb.defect(
            sdir,
            "toolbar_clip",
            title="Toolbar pills clip at narrow width",
            status="fixed",
            node_ids=["s0"],
            edge_ids=["e0"],
            source_frame=src_first,
            before_frame=app_base,
            after_frame=app_after,
            what_changed=["Toolbar pills collapse spacing cleanly at compact widths."],
        )

        b_path = resolve_baseline_path(tmp, "TestAppMac", "macOS")
        record_baseline_divergence(
            b_path,
            divergence_id="compact_toolbar",
            summary="Toolbar pills collapse cleanly.",
            backport_suggestion="Update prototype toolbar gap.",
            edge_id="e0",
        )

        rep = build_report(session_dir=sdir)
        md_txt = read_text(rep["summary_md"])
        html_txt = read_text(rep["index_html"])
        self.assertIn("media/e0/source_reference.png", md_txt)
        self.assertTrue(os.path.isfile(os.path.join(sdir, "report", "media", "e0", "source_reference.png")))
        self.assertIn("compact_toolbar", md_txt)
        self.assertIn("toolbar_clip", md_txt)
        self.assertIn("ar-entrance-src-ref", html_txt)
