"""Unit tests for authoritative session completion status in generated reports."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.ledger import init_behaviors_file
from _autorefine.map import upsert_path
from _autorefine.report import build_report
from tests.support.builders import HOME_STEP, SessionBuilder
from tests.support.files import read_text, write_text


class ReportCompletionStatusTests(unittest.TestCase):
    def test_session_without_behaviors_is_not_complete(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        proto = write_text(sb.path("repo", "p.html"), "<h1>Hi</h1>")
        boot = sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "2",
            "--root-screen", "home",
            "--source-path", proto, "--source-kind", "html_wireframe",
            "--instruction", "Build macOS app.",
            "--now", "2026-12-21T10:00:00Z",
            task="conv",
        )
        sdir = boot["session_dir"]
        mpath = boot["exploration_map_path"]
        upsert_path(mpath, path_id="p1", title="Home", priority="P0", steps=[dict(HOME_STEP)])
        init_behaviors_file(os.path.join(sdir, "behaviors.json"))

        rep = build_report(session_dir=sdir)
        md_empty = read_text(rep["summary_md"])
        self.assertNotIn("`COMPLETE`", md_empty)
        self.assertIn("`IN PROGRESS`", md_empty)
