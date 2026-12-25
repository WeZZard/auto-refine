"""Unit tests for authoritative session completion status in generated reports."""

from __future__ import annotations

import os
import unittest

from _autorefine.ledgers import init_behaviors_file
from _autorefine.exploration_map import upsert_edge, upsert_node
from _autorefine.report import build_report
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_text, write_text


class ReportCompletionStatusTests(unittest.TestCase):
    def test_session_without_behaviors_is_not_complete(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        proto = write_text(sb.path("repo", "p.html"), "<h1>Hi</h1>")
        boot = sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "2",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build macOS app.",
            "--now", "2026-12-21T10:00:00Z",
            task="conv",
        )
        sdir = boot["session_dir"]
        mpath = boot["exploration_map_path"]
        upsert_node(mpath, node_id="s0", screen="home")
        upsert_edge(mpath, edge_id="e0", kind="launch", from_node="entry", to_node="s0", status="pending")
        init_behaviors_file(os.path.join(sdir, "behaviors.json"))

        rep = build_report(session_dir=sdir)
        md_empty = read_text(rep["summary_md"])
        self.assertNotIn("`COMPLETE`", md_empty)
        self.assertIn("`IN PROGRESS`", md_empty)

    def test_refinement_only_session_with_open_defects_is_never_marked_complete(self) -> None:
        from _autorefine.ledgers import record_defect
        from _autorefine.report import finalize_session
        from _autorefine.session import evaluate_state
        from tests.support.files import read_json

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        boot = sb.bootstrap(
            cfg,
            "--mode", "until", "--until", "12:00",
            "--now", "2026-12-21T10:00:00Z",
            task="refine-only",
        )
        sdir = boot["session_dir"]
        state_path = boot["state_path"]
        mpath = boot["exploration_map_path"]
        upsert_node(mpath, node_id="s0", screen="home")
        upsert_edge(mpath, edge_id="e0", kind="launch", from_node="entry", to_node="s0", status="in_progress")
        for idx in (1, 2):
            record_defect(
                os.path.join(sdir, "defects.json"),
                defect_id=f"open_d{idx}",
                title=f"Unresolved polish defect {idx}",
                category="static",
                severity="high",
                status="open",
                node_ids=["s0"],
            )

        # Past cutoff: refinement-only session with open defects MUST be incomplete (not complete).
        ev = evaluate_state(read_json(state_path), "2026-12-21T12:05:00Z", for_wave=True, session_dir=sdir)
        self.assertEqual(ev.get("completion_status"), "incomplete")

        summary = finalize_session(
            state_path, now="2026-12-21T12:05:00Z", serve=False, host="127.0.0.1", port=None
        )
        self.assertEqual(summary["completion_status"], "incomplete")
        self.assertFalse(summary["baseline"]["completed"])
        banked = read_json(summary["baseline"]["baseline_path"])
        pending_ids = {item.get("defect_id") for item in banked.get("pending_items") or []}
        self.assertEqual(pending_ids, {"open_d1", "open_d2"})
