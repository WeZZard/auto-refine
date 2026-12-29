"""Unit tests for authoritative session completion status in generated reports."""

from __future__ import annotations

import os
import unittest

from _autorefine.exploration_map import upsert_edge, upsert_node
from _autorefine.report import build_report
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_text, write_text


class ReportCompletionStatusTests(unittest.TestCase):
    def test_snapshot_completion_ignores_changed_or_invalid_live_session_files(self) -> None:
        from _autorefine.report import package_source_context
        from tests.support.files import read_json, write_json

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session()
        brief_path = os.path.join(sdir, "brief.json")
        state_path = os.path.join(sdir, "state.json")
        report = dict(session_dir=sdir, repo_root=tmp, packaged_paths=[], now_override="2026-12-21T12:05:00Z")
        brief = read_json(brief_path)
        behavior = {"behavior_id": "b1", "status": "implemented"}
        active = {"mode": "rounds", "target_rounds": 1}
        expired = {"mode": "until", "cutoff": "2026-12-21T12:00:00Z"}

        def snapshot_status(state: dict, defects: list[dict]) -> str:
            context = package_source_context(
                **report, use_snapshot=True, brief=brief, state_doc=state, defects_list=defects,
                map_doc={"edges": [{"id": "e0", "behaviors": [behavior]}]}, divergences=[],
            )
            return context["completion_status"]

        defect = sb.defect(sdir, "d1", title="Clipped toolbar", status="open")
        write_json(state_path, expired)
        self.assertEqual(package_source_context(**report)["completion_status"], "incomplete")
        self.assertEqual(snapshot_status(expired, []), "complete")

        write_json(state_path, active)
        self.assertEqual(package_source_context(**report)["completion_status"], "in_progress")
        self.assertEqual(snapshot_status({}, []), "complete")

        for path in (state_path, brief_path, sb.map_path(sdir), sb.defects_path(sdir)):
            write_text(path, "{")
        self.assertEqual(snapshot_status(active, []), "in_progress")
        self.assertEqual(snapshot_status(expired, [defect]), "incomplete")
        self.assertEqual(snapshot_status({}, []), "complete")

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

        rep = build_report(session_dir=sdir)
        md_empty = read_text(rep["summary_md"])
        self.assertNotIn("`COMPLETE`", md_empty)
        self.assertIn("`IN PROGRESS`", md_empty)

    def test_deadline_banks_pending_quality_without_source_coverage_or_private_requirements(self) -> None:
        from _autorefine.exploration_map import ExplorationMap
        from _autorefine.report import finalize_session
        from tests.support.files import read_json

        sb = SessionBuilder(make_temp_dir(self))
        boot = sb.bootstrap(
            sb.project(), "--mode", "until", "--until", "12:00", "--now", "2026-12-21T10:00:00Z",
            "--instruction", "Polish the private launch experience.", task="refine-only",
        )
        path = sb.ensure_edge(boot["session_dir"], "e0")
        ExplorationMap(path).set_review(
            edge_id="e0", goal="refine", given="The app is closed.", when="Open it.",
            expectation="Use our confidential animation specification.",
        )
        summary = finalize_session(boot["state_path"], now="2026-12-21T12:05:00Z", serve=False, host="127.0.0.1", port=None)
        self.assertEqual(summary["completion_status"], "incomplete")
        self.assertEqual(summary["quality_summary"]["remaining"], 1)
        self.assertNotIn("behavior_summary", summary)
        banked = read_json(summary["baseline"]["baseline_path"])
        self.assertFalse(banked["completed"])
        self.assertEqual([i["kind"] for i in banked["pending_items"]], ["quality"])
        self.assertEqual(banked["pending_items"][0]["edge_id"], "e0")
        for key in ("summary_md", "index_html"):
            text = read_text(summary["report"][key])
            self.assertIn("Build Quality", text)
            self.assertNotIn("confidential animation", text)
            self.assertNotIn("private launch experience", text)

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
