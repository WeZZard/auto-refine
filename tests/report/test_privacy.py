"""Unit tests for default omission of verbatim user quotes from reports."""

from __future__ import annotations

import tempfile
import unittest

from _autorefine.map import upsert_edge, upsert_node
from _autorefine.report import build_report
from tests.support.builders import SessionBuilder
from tests.support.files import read_text, write_text


class ReportPrivacyTests(unittest.TestCase):
    def test_report_omits_raw_user_quotes(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        proto = write_text(sb.path("repo", "p.html"), "<h1>Hi</h1>")
        private_quote = "PRIVATE_INTERNAL_QUOTE_TOKEN_9941: match our internal deck."
        boot = sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", private_quote,
        )
        sdir = boot["session_dir"]
        mpath = boot["exploration_map_path"]
        upsert_node(mpath, node_id="s0", screen="home")
        upsert_edge(mpath, edge_id="e0", kind="launch", from_node="entry", to_node="s0")
        fpng = sb.png("f.png")
        sb.behavior(sdir, "b1", frames=[fpng], edge_id="e0", title="Title", given="Ready.", when="Open.", then_source="Shown.")

        rep = build_report(session_dir=sdir)
        html_out = read_text(rep["index_html"])
        md_out = read_text(rep["summary_md"])
        self.assertNotIn("PRIVATE_INTERNAL_QUOTE_TOKEN_9941", html_out)
        self.assertNotIn("PRIVATE_INTERNAL_QUOTE_TOKEN_9941", md_out)
