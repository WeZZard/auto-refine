"""End-to-end prototype conversion, two-judge reconciliation, reporting, and re-sync workflow."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from typing import Any

from tests.support.files import read_json, read_text, write_text
from tests.support.media import make_png
from tests.support.processes import run_cli_json


class PrototypeConversionWorkflowTests(unittest.TestCase):
    def test_wireframe_to_app_session_completes_and_resyncs(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        conv_repo = os.path.join(tmp, "convert_app")
        proto_dir = os.path.join(conv_repo, "design")
        proto_html = os.path.join(proto_dir, "wireframe.html")
        write_text(os.path.join(proto_dir, "tokens.css"), "body { margin: 0; }\n")
        write_text(proto_html, '<!doctype html><link rel="stylesheet" href="tokens.css"><body><h1>Devices</h1></body>\n')

        cfg_conv = os.path.join(conv_repo, ".auto-refine", "config.json")
        verbatim_quote = "I have an HTML wireframe. I want to build a macOS app based on this."
        first_boot, initial_locked_hash = self._bootstrap_and_verify_source_lock(
            conv_repo, cfg_conv, proto_html, verbatim_quote
        )
        first_session_dir = first_boot["session_dir"]
        first_map_path = first_boot["exploration_map_path"]

        self._verify_guidelines_and_capability_gate(tmp, conv_repo, first_session_dir)

        green_png = make_png(os.path.join(tmp, "green.png"), color="green")
        red_png = make_png(os.path.join(tmp, "red.png"), color="red")
        first_src_caps, first_app_caps = self._seed_captures_and_behaviors(first_session_dir, green_png, red_png)

        self._audit_and_reconcile_behaviors(first_session_dir, first_src_caps, first_app_caps, green_png, verbatim_quote)
        self._build_and_verify_conversion_report(first_session_dir, first_map_path, green_png, red_png)
        self._resync_after_wireframe_edit(
            conv_repo,
            cfg_conv,
            proto_html,
            first_session_dir,
            first_map_path,
            first_src_caps,
            initial_locked_hash,
            red_png,
        )

    def _bootstrap_and_verify_source_lock(
        self, conv_repo: str, cfg_conv: str, proto_html: str, verbatim_quote: str
    ) -> tuple[dict[str, Any], str]:
        run_cli_json(
            "refine_controller.py", "init-config",
            "--config", cfg_conv,
            "--app-name", "Computer",
            "--platform", "macOS 27 (AppKit)",
            "--principle", "Follow macOS 27 Liquid Glass.",
            "--ui-test-command", "true",
            "--full-test-command", "true",
        )
        boot = run_cli_json(
            "refine_controller.py", "bootstrap-session",
            "--config", cfg_conv,
            "--runs-root", os.path.join(conv_repo, ".auto-refine", "runs"),
            "--task", "wireframe-build",
            "--mode", "rounds", "--rounds", "1",
            "--root-screen", "devices_canvas",
            "--source-path", proto_html,
            "--source-kind", "html_wireframe",
            "--source-label", "your wireframe",
            "--instruction", verbatim_quote,
            "--target-version", "27",
            "--ui-technology", "AppKit",
            "--now", "2026-12-21T10:00:00Z",
        )
        brief = read_json(boot["brief_path"])
        locked_hash = brief["product_a"]["sha256"]
        locked_entry = brief["product_a"]["entry_path"]
        self.assertTrue(os.path.isfile(locked_entry))
        self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(locked_entry), "tokens.css")))
        self.assertEqual(brief["instructions"][0]["quote"], verbatim_quote)

        write_text(
            proto_html,
            '<!doctype html><link rel="stylesheet" href="tokens.css"><body><h1>Devices v2 Edited Mid-Run</h1></body>\n',
        )
        self.assertNotIn("Devices v2", read_text(locked_entry))
        return boot, locked_hash

    def _verify_guidelines_and_capability_gate(self, tmp: str, conv_repo: str, session_dir: str) -> None:
        guide = run_cli_json(
            "session_brief.py", "save-guideline",
            "--guidelines-root", os.path.join(conv_repo, ".auto-refine", "guidelines"),
            "--session-dir", session_dir,
            "--platform", "macOS", "--version", "27", "--ui-technology", "AppKit",
            "--title", "Apple HIG — Liquid Glass Materials",
            "--url", "https://developer.apple.com/design/human-interface-guidelines/materials",
            "--content", "Use translucent glass only on the floating control layer.",
        )
        self.assertTrue(os.path.isfile(guide["saved_path"]))

        unsup_dir = os.path.join(tmp, "unsupported_session")
        run_cli_json(
            "session_brief.py", "init",
            "--session-dir", unsup_dir,
            "--self-reference",
            "--target-platform", "Android", "--target-version", "16", "--ui-technology", "Jetpack Compose",
        )
        cap_out = run_cli_json(
            "session_brief.py", "check-capabilities",
            "--session-dir", unsup_dir, "--skip-live-doctor",
            expect_rc=12,
        )
        self.assertFalse(cap_out["ready"])

    def _seed_captures_and_behaviors(self, session_dir: str, green_png: str, red_png: str) -> tuple[str, str]:
        src_caps = os.path.join(session_dir, "product-a", "captures")
        app_caps = os.path.join(session_dir, "app_captures")
        os.makedirs(os.path.join(src_caps, "panel_open", "pair_panel_open"), exist_ok=True)
        os.makedirs(os.path.join(app_caps, "panel_open", "pair_panel_open"), exist_ok=True)
        for fn in ("before.png", "t_0133ms.png", "t_0280ms.png", "settled.png"):
            shutil.copy2(green_png, os.path.join(src_caps, "panel_open", "pair_panel_open", fn))
        shutil.copy2(green_png, os.path.join(src_caps, "sheet_close.png"))
        shutil.copy2(red_png, os.path.join(app_caps, "panel_open", "pair_panel_open", "before.png"))
        shutil.copy2(green_png, os.path.join(app_caps, "panel_open", "pair_panel_open", "settled.png"))
        shutil.copy2(green_png, os.path.join(app_caps, "sheet_close.png"))

        run_cli_json(
            "interaction_pairs.py", "init-behaviors",
            "--session-dir", session_dir, "--source-label", "wireframe", "--app-label", "Computer",
        )
        run_cli_json(
            "interaction_pairs.py", "upsert-behavior",
            "--session-dir", session_dir, "--behavior-id", "bad_selector", "--scenario-id", "panel_open",
            "--title", "Open panel", "--given", "Canvas is visible.", "--when", "Click device.",
            "--then-source", "Element .floating-inspector slides in.",
            "--source-frames", green_png,
            expect_rc=2,
        )
        run_cli_json(
            "interaction_pairs.py", "upsert-behavior",
            "--session-dir", session_dir, "--behavior-id", "panel_slides_in", "--scenario-id", "panel_open",
            "--pair-id", "pair_panel_open", "--aspect", "motion",
            "--title", "Details panel slides in smoothly",
            "--given", "The Devices canvas is visible.",
            "--when", "You click the MacBook-Air device.",
            "--then-source", "A details panel slides in from the right and fades in over about 280 ms while the canvas stays still.",
            "--motion-summary", "slide 280 ms, fade 200 ms",
            "--source-frames", green_png,
        )
        run_cli_json(
            "interaction_pairs.py", "upsert-behavior",
            "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc", "--scenario-id", "sheet_close",
            "--pair-id", "pair_sheet_close", "--aspect", "motion",
            "--title", "Add Device sheet dismisses on Escape",
            "--given", "The Add Device sheet is open.",
            "--when", "You press Escape.",
            "--then-source", "The sheet dismisses immediately.",
            "--source-frames", green_png,
        )
        return src_caps, app_caps

    def _audit_and_reconcile_behaviors(
        self, session_dir: str, src_caps: str, app_caps: str, green_png: str, verbatim_quote: str
    ) -> None:
        run_cli_json(
            "refine_controller.py", "record-round",
            "--session-dir", session_dir, "--wave", "1", "--round-id", "round_01",
            "--status", "pass", "--duration-sec", "90", "--now", "2026-12-21T10:02:00Z",
        )
        chk_inc = run_cli_json("refine_controller.py", "check", "--session-dir", session_dir, "--for-wave", expect_rc=0)
        self.assertEqual(chk_inc["behaviors_remaining"], 2)

        prep_obs = run_cli_json(
            "pair_audit_jobs.py", "prepare",
            "--session-dir", session_dir, "--source-captures", src_caps, "--app-captures", app_caps,
        )
        self.assertIsNone(prep_obs["jobs"][0]["judge_1_prompt"])

        run_cli_json(
            "interaction_pairs.py", "record-app-observation",
            "--session-dir", session_dir, "--behavior-id", "panel_slides_in",
            "--then-app", "The details panel slides in from the right edge over 280 ms.", "--app-frames", green_png,
        )
        run_cli_json(
            "interaction_pairs.py", "record-app-observation",
            "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc",
            "--then-app", "The Add Device sheet slides and fades out smoothly on Escape.", "--app-frames", green_png,
        )

        prep_judges = run_cli_json(
            "pair_audit_jobs.py", "prepare",
            "--session-dir", session_dir, "--source-captures", src_caps, "--app-captures", app_caps,
        )
        self.assertNotIn("source_", read_text(prep_judges["jobs"][0]["observe_app_prompt"]))
        self.assertIn(verbatim_quote, read_text(prep_judges["jobs"][0]["judge_1_prompt"]))

        split_out = run_cli_json(
            "pair_audit_jobs.py", "reconcile", "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc",
            "--judge1-verdict", "implemented", "--judge1-note", "Dismisses cleanly in app_00.",
            "--judge2-verdict", "missing", "--judge2-note", "Animates instead of instant cut in app_00 vs source_00.",
            expect_rc=11,
        )
        self.assertEqual(split_out["action"], "rejudge_once")

        run_cli_json(
            "pair_audit_jobs.py", "reconcile", "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc",
            "--judge1-verdict", "implemented", "--judge1-note", "Dismisses cleanly in app_00.",
            "--judge2-verdict", "missing", "--judge2-note", "Animates instead of instant cut in app_00 vs source_00.",
            "--tiebreaker-verdict", "implemented", "--tiebreaker-note", "Standard macOS sheet animation in app_00 implements source_00 close.",
        )
        run_cli_json(
            "pair_audit_jobs.py", "reconcile", "--session-dir", session_dir, "--behavior-id", "panel_slides_in",
            "--judge1-verdict", "implemented", "--judge1-note", "Panel slides smoothly across app_00 and app_01.",
            "--judge2-verdict", "implemented", "--judge2-note", "Confirmed in app_01 against source_01.",
        )

        chk_done = run_cli_json("refine_controller.py", "check", "--session-dir", session_dir, "--for-wave", expect_rc=10)
        self.assertEqual(chk_done["completion_status"], "complete")

    def _build_and_verify_conversion_report(
        self, session_dir: str, map_path: str, green_png: str, red_png: str
    ) -> None:
        run_cli_json(
            "exploration_map.py", "upsert-path",
            "--map", map_path, "--path-id", "open_inspector", "--title", "Open Device Inspector", "--priority", "P0",
            "--steps-json", json.dumps([{
                "from_screen": "devices_canvas", "to_screen": "device_inspector",
                "action": "Click MacBook-Air", "accessibility_target": "button: MacBook-Air", "expected_outcome": "Inspector slides in",
                "interaction_pair": {
                    "pair_id": "pair_panel_open", "scenario_id": "panel_open", "mode": "interaction",
                    "source_input": {"kind": "click", "target": "#macAirBtn", "description": "Click device"},
                    "app_input": {"kind": "click", "target": "MacBook-Air", "path": "hardware", "description": "Pixel click"},
                    "state": "judged", "verdict": "implemented",
                },
            }]),
        )
        run_cli_json(
            "exploration_map.py", "record-defect",
            "--map", map_path, "--path-id", "open_inspector", "--defect-id", "panel_slide",
            "--title", "Inspector panel appears without entrance slide transition",
            "--category", "motion", "--severity", "high", "--status", "fixed",
            "--scene-screen", "device_inspector", "--step-index", "1",
            "--source-frame", green_png, "--source-note", "280 ms slide-in",
            "--before-frame", red_png, "--after-frame", green_png,
            "--what-changed", "The device inspector panel now slides and fades in smoothly over 280 ms when selecting a device.",
            "--fix-summary", "Animate inspector constraint and alpha.",
            "--changed-files", "Sources/DevicesViewController.swift",
            "--round-id", "round_01", "--wave", "1",
        )
        run_cli_json(
            "interaction_pairs.py", "record-divergence",
            "--map", map_path, "--divergence-id", "narrow_toolbar_spacing", "--scenario-id", "panel_open",
            "--path-id", "open_inspector", "--defect-id", "panel_slide",
            "--summary", "Toolbar buttons compact spacing at narrow window widths.",
            "--backport-suggestion", "Reduce toolbar gap below 1100 px in the wireframe.",
        )

        report_out = run_cli_json("build_report.py", "--session-dir", session_dir)
        summary_md = read_text(report_out["summary_md"])
        index_html = read_text(report_out["index_html"])
        self.assertNotIn("Product A", summary_md)
        self.assertNotIn("Product B", summary_md)
        self.assertIn("| Wireframe | App Before | App After |", summary_md)
        self.assertIn("Back-Port List", summary_md)
        self.assertIn("ar-source-context-script", index_html)

    def _resync_after_wireframe_edit(
        self,
        conv_repo: str,
        cfg_conv: str,
        proto_html: str,
        first_session_dir: str,
        first_map_path: str,
        first_src_caps: str,
        initial_locked_hash: str,
        red_png: str,
    ) -> None:
        second_boot = run_cli_json(
            "refine_controller.py", "bootstrap-session",
            "--config", cfg_conv,
            "--runs-root", os.path.join(conv_repo, ".auto-refine", "runs"),
            "--task", "wireframe-sync",
            "--mode", "until", "--until", "2026-12-21T11:00:00Z", "--buffer-minutes", "20",
            "--root-screen", "devices_canvas",
            "--source-path", proto_html, "--source-kind", "html_wireframe",
            "--source-label", "your wireframe", "--instruction", "Bring the app up to date.",
            "--previous-session-dir", first_session_dir, "--now", "2026-12-21T10:00:00Z",
        )
        second_session_dir = second_boot["session_dir"]
        second_map_path = second_boot["exploration_map_path"]
        self.assertNotEqual(read_json(second_boot["brief_path"])["product_a"]["sha256"], initial_locked_hash)

        second_src_caps = os.path.join(second_session_dir, "product-a", "captures")
        shutil.copytree(first_src_caps, second_src_caps)
        shutil.copy2(red_png, os.path.join(second_src_caps, "panel_open", "pair_panel_open", "settled.png"))
        shutil.copy2(os.path.join(first_session_dir, "behaviors.json"), os.path.join(second_session_dir, "behaviors.json"))

        sync_obj = run_cli_json(
            "interaction_pairs.py", "sync-diff",
            "--prev-behaviors", os.path.join(first_session_dir, "behaviors.json"),
            "--curr-behaviors", os.path.join(second_session_dir, "behaviors.json"),
            "--prev-captures", first_src_caps, "--curr-captures", second_src_caps,
            "--prev-map", first_map_path, "--curr-map", second_map_path,
        )
        self.assertEqual(sync_obj["unchanged_scenarios"], ["sheet_close"])
        self.assertEqual(sync_obj["changed_scenarios"], ["panel_open"])
        self.assertEqual(sync_obj["carried_implemented_behaviors"], ["sheet_closes_esc"])
        self.assertEqual(sync_obj["reopened_behaviors"], ["panel_slides_in"])
        self.assertEqual(len(sync_obj["divergences_on_changed_scenarios"]), 1)

        chk_cut = run_cli_json(
            "refine_controller.py", "check",
            "--session-dir", second_session_dir, "--for-wave", "--now", "2026-12-21T10:45:00Z",
            expect_rc=10,
        )
        self.assertEqual(chk_cut["completion_status"], "incomplete")
        self.assertEqual([beh["behavior_id"] for beh in chk_cut["missing_behaviors"]], ["panel_slides_in"])
