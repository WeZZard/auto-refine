"""CLI contract tests for build_report.py exit code and generated report files."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import read_text
from tests.support.processes import run_cli_json


class BuildReportCliTests(unittest.TestCase):
    def test_build_report_exits_0_and_writes_summary_and_html(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.path("session")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))

        payload = run_cli_json("build_report.py", "--session-dir", sdir, expect_rc=0)
        summary_path = os.path.join(sdir, "report", "summary.md")
        index_path = os.path.join(sdir, "report", "index.html")
        self.assertEqual(payload["summary_md"], os.path.abspath(summary_path))
        self.assertEqual(payload["index_html"], os.path.abspath(index_path))
        self.assertTrue(os.path.isfile(summary_path))
        self.assertTrue(os.path.isfile(index_path))
        self.assertIn("Before / After Comparison Summary", read_text(summary_path))
        self.assertIn("<html", read_text(index_path))
