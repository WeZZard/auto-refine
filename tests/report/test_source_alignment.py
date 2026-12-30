"""Unit tests for v2 edge source captures, standalone defects, and committed baseline divergences in reports."""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest

from _autorefine.exploration_map import record_edge_capture, upsert_node
from _autorefine.report import build_report, inject_source_html
from _autorefine.session import record_baseline_divergence, resolve_baseline_path
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_text


class ReportSourceAlignmentTests(unittest.TestCase):
    def test_scene_entrance_uses_destination_start_settled_fallback_and_explicit_frame(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session()
        mpath = sb.ensure_edge(sdir)
        start = sb.png("home.png", color="green")
        settled = sb.png("detail.png", color="blue")
        chosen = sb.png("session", "menu.png", color="black")
        record_edge_capture(mpath, edge_id="e1", slot="source_capture", capture=sb.png("source.png", color="red"))
        record_edge_capture(mpath, edge_id="e1", slot="final_capture", capture={"frames": [start, settled]})

        def entrances() -> dict[str, bytes]:
            report = build_report(session_dir=sdir, stitch_videos=False)
            index = Path(report["index_html"])
            model = json.JSONDecoder().raw_decode(index.read_text().split("const MODEL = ", 1)[1])[0]
            return {
                screen["screen_id"]: (index.parent / screen["entrance_frame_rel"]).read_bytes()
                for screen in model["screens"] if screen.get("entrance_frame_rel")
            }

        self.assertEqual(entrances(), {"home": Path(start).read_bytes(), "detail": Path(settled).read_bytes()})
        updated = upsert_node(mpath, node_id="s0", screen="home", entrance_frame="menu.png")
        self.assertEqual(updated["dataset_id"], "standard")
        self.assertEqual(entrances()["home"], Path(chosen).read_bytes())
        upsert_node(mpath, node_id="s0", screen="home", entrance_frame="")
        self.assertEqual(entrances()["home"], Path(start).read_bytes())

    def test_app_source_is_distinct_from_the_named_destination(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session(
            source_kind="product", source_paths=[sb.path("Notes.app")],
            destination_name="Notes for iPad", destination_platform="iPadOS",
        )
        sb.behavior(sdir, "launch", edge_id="e0", frames=[sb.png("launch.png")])
        report = build_report(session_dir=sdir)
        self.assertIn("| Source (app) | Destination (Notes for iPad) |", read_text(report["summary_md"]))
        self.assertIn('"source_label": "Source (app)"', read_text(report["index_html"]))

    def test_paired_report_embeds_the_full_behavior_checklist_once(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        private_quote = "Follow the private launch notes."
        sdir = sb.paired_session(instructions=[private_quote], destination_name="your daybook")
        frames = [sb.png("frame.png")]
        launch = sb.behavior(
            sdir, "launch", frames=frames, edge_id="e0", title="Today at launch",
            given="The app is closed.", when="You open the app.", then_source="Today is selected.",
        )
        sb.observation(sdir, "launch", frames=frames, then_app="Yesterday is selected.")
        panel = sb.behavior(sdir, "panel", frames=frames)
        sb.observation(sdir, "panel", frames=frames, then_app="The panel stays closed.")

        rep = build_report(session_dir=sdir)
        html_txt = read_text(rep["index_html"])
        md_txt = read_text(rep["summary_md"])
        self.assertIn("Behavior Checklist", html_txt)
        self.assertIn("| Source (prototype) | Destination (Daybook) |", md_txt)
        self.assertIn('"source_label": "Source (prototype)"', html_txt)
        self.assertIn('"app_label": "Destination (Daybook)"', html_txt)
        self.assertNotIn(private_quote, html_txt)
        self.assertNotIn(private_quote, md_txt)
        for behavior in (launch, panel):
            for field in ("title", "given", "when", "then_source"):
                self.assertIn(behavior[field], html_txt)
                self.assertIn(behavior[field], md_txt)

        # Pending items also appear in the summary. Only the full checklist includes destination observations.
        for observation in ("Yesterday is selected.", "The panel stays closed."):
            with self.subTest(observation=observation):
                self.assertIn(observation, md_txt)
                self.assertEqual(html_txt.count(observation), 1)

    def test_standalone_fragment_includes_the_checklist_without_a_report_model(self) -> None:
        fragment = '<div id="stage-review-content"><div class="detail-panel"></div></div>'
        context = {
            "source_label": "source_artifact preview",
            "app_label": "destination_app demo",
            "behaviors": [{"title": "Preview markup", "then_source": "The closing tag </script> appears."}],
        }
        html_txt = inject_source_html(fragment, {"source_context": context})
        self.assertIn(fragment, html_txt)
        self.assertIn("Behavior Checklist", html_txt)
        self.assertIn("Source preview", html_txt)
        self.assertIn("Destination demo", html_txt)
        self.assertIn("Preview markup", html_txt)
        self.assertIn("The closing tag", html_txt)
        self.assertNotIn("The closing tag </script>", html_txt)

    def test_report_shows_source_capture_defect_and_baseline_divergences(self) -> None:
        tmp = make_temp_dir(self)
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
        self.assertTrue(os.path.isfile(os.path.join(rep["media_dir"], "e0", "source_reference.png")))
        self.assertIn("compact_toolbar", md_txt)
        self.assertIn("Destination Fixes & Source Back-Port List", md_txt)
        self.assertIn("toolbar_clip", md_txt)
        self.assertIn("ar-entrance-src-ref", html_txt)
