"""CLI contract tests for build_report.py exit code and generated report files."""

from __future__ import annotations

import io
import os
import unittest
from unittest import mock

from _autorefine import report
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text
from tests.support.processes import run_cli_json


class BuildReportCliTests(unittest.TestCase):
    def test_build_report_missing_session_dir_returns_exit_two(self) -> None:
        tmp = make_temp_dir(self)
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertEqual(report.cli_main(["build", "--session-dir", os.path.join(tmp, "missing")]), 2)

    def test_build_report_exits_0_and_writes_summary_and_html(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.path("session")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))

        payload = run_cli_json("autorefine.py", "report", "build", "--session-dir", sdir, expect_rc=0)
        current_path = os.path.join(sdir, "report", "current.json")
        self.assertEqual(payload["current_json"], os.path.abspath(current_path))
        self.assertTrue(os.path.isfile(current_path))
        current = read_json(current_path)
        summary_path = os.path.join(sdir, "report", current["summary_md"])
        index_path = os.path.join(sdir, "report", current["index_html"])
        self.assertEqual(payload["summary_md"], os.path.abspath(summary_path))
        self.assertEqual(payload["index_html"], os.path.abspath(index_path))
        self.assertTrue(os.path.isfile(summary_path))
        self.assertTrue(os.path.isfile(index_path))
        self.assertTrue(os.path.isfile(os.path.join(sdir, "report", "index.html")))
        self.assertIn("Before / After Comparison Summary", read_text(summary_path))
        self.assertIn("<html", read_text(index_path))
