"""Unit tests for display-label sanitization and Markdown table escaping in reports."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.ledger import init_behaviors_file
from _autorefine.report import build_report
from _autorefine.session import init_or_update_brief
from tests.support.builders import SessionBuilder
from tests.support.files import read_text


class ReportMarkdownTests(unittest.TestCase):
    def test_internal_labels_are_replaced(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.path("session")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        init_or_update_brief(
            os.path.join(sdir, "brief.json"),
            source_kind="prototype",
            source_paths=[sb.path("proto.html")],
            instructions=["Build app."],
            destination_name="destination_app",
            destination_target="AppMac",
            destination_platform="macOS",
        )
        fpng = sb.png("f.png")
        init_behaviors_file(sb.behaviors_path(sdir))
        sb.behavior(
            sdir,
            "b1",
            frames=[fpng],
            edge_id="e0",
            title="Toolbar status",
            given="Toolbar visible.",
            when="View header.",
            then_source="Shows online status.",
        )

        rep = build_report(session_dir=sdir)
        md_txt = read_text(rep["summary_md"])
        html_txt = read_text(rep["index_html"])
        self.assertNotIn("source_artifact", md_txt)
        self.assertNotIn("destination_app", md_txt)
        self.assertNotIn("source_artifact", html_txt)
        self.assertNotIn("destination_app", html_txt)

    def test_pipes_and_newlines_stay_in_one_row(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.path("session")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        fpng = sb.png("f.png")
        init_behaviors_file(sb.behaviors_path(sdir))
        sb.behavior(
            sdir,
            "b_pipe",
            frames=[fpng],
            edge_id="e0",
            title="Status | Pill",
            given="Toolbar visible.",
            when="View header.",
            then_source="Shows Online | 1 Mac\nSecond line.",
        )

        rep = build_report(session_dir=sdir)
        md_txt = read_text(rep["summary_md"])
        rows = [ln for ln in md_txt.splitlines() if "b_pipe" in ln]
        self.assertEqual(len(rows), 1)
        self.assertIn("\\|", rows[0])
        self.assertIn("<br>", rows[0])
