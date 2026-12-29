"""End-to-end prototype sync, two-judge reconciliation, standalone defects, reporting, and VCS-first incremental baseline workflow."""

from __future__ import annotations

import json
import os
import shutil
import unittest
from typing import Any

from tests.support.builders import quality_vote
from tests.support.files import make_temp_dir, read_json, read_text, write_text
from tests.support.media import make_png
from tests.support.processes import run_cli_json


class PrototypeConversionWorkflowTests(unittest.TestCase):
    def test_prototype_to_product_session_completes_banks_baseline_and_diffs_incrementally(self) -> None:
        tmp = make_temp_dir(self)
        conv_repo = os.path.join(tmp, "convert_app")
        proto_dir = os.path.join(conv_repo, "design")
        proto_html = os.path.join(proto_dir, "prototype.html")
        write_text(os.path.join(proto_dir, "tokens.css"), "body { margin: 0; }\n")
        write_text(proto_html, '<!doctype html><link rel="stylesheet" href="tokens.css"><body><h1>Devices</h1></body>\n')

        cfg_conv = os.path.join(conv_repo, ".auto-refine", "config.json")
        verbatim_quote = "I have a prototype. Build a macOS 27 AppKit app from this."
        first_boot, initial_locked_hash = self._bootstrap_and_verify_source_lock(
            conv_repo, cfg_conv, proto_html, verbatim_quote
        )
        first_session_dir = first_boot["session_dir"]
        first_map_path = first_boot["exploration_map_path"]

        self._verify_guidelines_and_capability_gate(tmp, conv_repo, first_session_dir)

        green_png = make_png(os.path.join(tmp, "green.png"), color="green")
        red_png = make_png(os.path.join(tmp, "red.png"), color="red")
        first_src_caps, first_app_caps = self._seed_graph_captures_and_behaviors(
            first_session_dir, first_map_path, green_png, red_png
        )

        self._audit_and_reconcile_behaviors(first_session_dir, first_map_path, first_src_caps, first_app_caps, green_png, verbatim_quote)
        baseline_path = self._record_defect_divergence_build_report_and_bank_baseline(
            conv_repo, first_session_dir, first_map_path, green_png, red_png
        )
        self._resync_after_prototype_edit(
            conv_repo,
            cfg_conv,
            proto_html,
            baseline_path,
            initial_locked_hash,
            green_png,
        )

    def _bootstrap_and_verify_source_lock(
        self, conv_repo: str, cfg_conv: str, proto_html: str, verbatim_quote: str
    ) -> tuple[dict[str, Any], str]:
        run_cli_json(
            "autorefine.py", "session", "init-config",
            "--config", cfg_conv,
            "--app-name", "Computer",
            "--platform", "macOS 27",
            "--principle", "Follow macOS 27 Liquid Glass.",
            "--ui-test-command", "true",
            "--full-test-command", "true",
        )
        boot = run_cli_json(
            "autorefine.py", "session", "bootstrap",
            "--config", cfg_conv,
            "--runs-root", os.path.join(conv_repo, ".auto-refine", "runs"),
            "--project-path", conv_repo,
            "--product", "Computer",
            "--target", "ComputerMac",
            "--platform", "macOS",
            "--task", "prototype-build",
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_html,
            "--source-kind", "prototype",
            "--instruction", verbatim_quote,
            "--target-version", "27",
            "--now", "2026-12-21T10:00:00Z",
        )
        brief = read_json(boot["brief_path"])
        locked_hash = brief["source"]["sha256"]
        locked_entry = brief["source"]["entry_path"]
        self.assertEqual(brief["source"]["kind"], "prototype")
        self.assertNotIn("name", brief["source"])
        self.assertNotIn("ui_technology", brief["destination"])
        self.assertTrue(os.path.isfile(locked_entry))
        self.assertTrue(os.path.isfile(os.path.join(os.path.dirname(locked_entry), "tokens.css")))
        self.assertEqual(brief["instructions"][0]["quote"], verbatim_quote)

        # Prototype study files wired into manifest.json
        write_text(os.path.join(boot["session_dir"], "source", "environment.json"), '{"schema_version": 1, "controls": []}')
        write_text(os.path.join(boot["session_dir"], "source", "data_schema.json"), '{"type": "object"}')
        write_text(os.path.join(boot["session_dir"], "source", "datasets", "standard_devices.json"), '{"devices": []}')
        write_text(os.path.join(boot["session_dir"], "source", "data_flow.json"), '{"schema_version": 1, "flows": []}')
        refreshed = run_cli_json("autorefine.py", "session", "refresh-manifest", "--session-dir", boot["session_dir"])
        self.assertEqual(refreshed["artifacts"]["environment"], "source/environment.json")
        self.assertEqual(refreshed["artifacts"]["datasets"], ["source/datasets/standard_devices.json"])

        write_text(
            proto_html,
            '<!doctype html><link rel="stylesheet" href="tokens.css"><body><h1>Devices v2 Edited Mid-Run</h1></body>\n',
        )
        self.assertNotIn("Devices v2", read_text(locked_entry))
        return boot, locked_hash

    def _verify_guidelines_and_capability_gate(self, tmp: str, conv_repo: str, session_dir: str) -> None:
        guide = run_cli_json(
            "autorefine.py", "session", "save-guideline",
            "--guidelines-root", os.path.join(conv_repo, ".auto-refine", "guidelines"),
            "--session-dir", session_dir,
            "--platform", "macOS", "--version", "27",
            "--title", "Apple HIG — Liquid Glass Materials",
            "--url", "https://developer.apple.com/design/human-interface-guidelines/materials",
            "--content", "Use translucent glass only on the floating control layer.",
        )
        self.assertTrue(os.path.isfile(guide["saved_path"]))

        unsup_dir = os.path.join(tmp, "unsupported_session")
        run_cli_json(
            "autorefine.py", "session", "init-brief",
            "--session-dir", unsup_dir,
            "--self-reference",
            "--destination-platform", "Android", "--destination-version", "16",
        )
        cap_out = run_cli_json(
            "autorefine.py", "session", "check-capabilities",
            "--session-dir", unsup_dir, "--skip-live-doctor",
            expect_rc=2,
        )
        self.assertFalse(cap_out["ready"])

    def _seed_graph_captures_and_behaviors(
        self, session_dir: str, map_path: str, green_png: str, red_png: str
    ) -> tuple[str, str]:
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-node",
            "--map", map_path, "--node-id", "s0", "--screen", "devices_canvas", "--title", "Devices",
            "--environment-json", '{"appearance":"light","window_size":"1280x800","network":"online"}',
            "--dataset-id", "standard_devices",
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-node",
            "--map", map_path, "--node-id", "s1", "--screen", "device_inspector", "--title", "Inspector",
            "--environment-json", '{"appearance":"light","window_size":"1280x800","network":"online"}',
            "--dataset-id", "standard_devices",
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-edge",
            "--map", map_path, "--edge-id", "e0", "--kind", "launch", "--from-node", "entry", "--to-node", "s0",
            "--status", "passed",
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-edge",
            "--map", map_path, "--edge-id", "e1", "--kind", "ui_action", "--from-node", "s0", "--to-node", "s1",
            "--action", "Click MacBook-Air",
            "--surface-json", '{"kind":"responder_chain","target":"selectDevice:"}',
            "--status", "pending",
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-edge",
            "--map", map_path, "--edge-id", "e2", "--kind", "ui_action", "--from-node", "s1", "--to-node", "s0",
            "--action", "Press Escape",
            "--surface-json", '{"kind":"keyboard","target":"Escape"}',
            "--status", "pending",
        )

        src_caps = os.path.join(session_dir, "source", "captures")
        app_caps = os.path.join(session_dir, "app_captures")
        os.makedirs(os.path.join(src_caps, "e1"), exist_ok=True)
        os.makedirs(os.path.join(app_caps, "e1"), exist_ok=True)
        for fn in ("before.png", "t_0133ms.png", "t_0280ms.png", "settled.png"):
            shutil.copy2(green_png, os.path.join(src_caps, "e1", fn))
        shutil.copy2(green_png, os.path.join(src_caps, "e2.png"))
        shutil.copy2(red_png, os.path.join(app_caps, "e1", "before.png"))
        shutil.copy2(green_png, os.path.join(app_caps, "e1", "settled.png"))
        shutil.copy2(green_png, os.path.join(app_caps, "e2.png"))

        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-behavior",
            "--session-dir", session_dir, "--behavior-id", "bad_selector", "--edge-id", "e1",
            "--title", "Open panel", "--given", "Canvas is visible.", "--when", "Click device.",
            "--then-source", "Element .floating-inspector slides in.",
            "--source-frames", green_png,
            expect_rc=2,
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-behavior",
            "--session-dir", session_dir, "--behavior-id", "panel_slides_in", "--edge-id", "e1",
            "--title", "Details panel slides in smoothly",
            "--given", "The Devices canvas is visible.",
            "--when", "You click the MacBook-Air device.",
            "--then-source", "A details panel slides in from the right and fades in over about 280 ms while the canvas stays still.",
            "--motion-summary", "slide 280 ms, fade 200 ms",
            "--source-frames", green_png,
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-behavior",
            "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc", "--edge-id", "e2",
            "--title", "Add Device sheet dismisses on Escape",
            "--given", "The Add Device sheet is open.",
            "--when", "You press Escape.",
            "--then-source", "The sheet dismisses immediately.",
            "--source-frames", green_png,
        )
        return src_caps, app_caps

    def _audit_and_reconcile_behaviors(
        self, session_dir: str, map_path: str, src_caps: str, app_caps: str, green_png: str, verbatim_quote: str
    ) -> None:
        run_cli_json(
            "autorefine.py", "session", "record-round",
            "--session-dir", session_dir, "--wave", "1", "--round-id", "round_01", "--edge-id", "e1",
            "--status", "pass", "--duration-sec", "90", "--now", "2026-12-21T10:02:00Z",
        )
        chk_inc = run_cli_json("autorefine.py", "session", "check", "--session-dir", session_dir, "--for-wave", expect_rc=0)
        self.assertEqual(chk_inc["behaviors_remaining"], 2)

        prep_obs = run_cli_json(
            "autorefine.py", "audit", "prepare",
            "--session-dir", session_dir, "--source-captures", src_caps, "--app-captures", app_caps,
        )
        self.assertIsNone(prep_obs["jobs"][0]["judge_1_prompt"])

        run_cli_json(
            "autorefine.py", "exploration-map", "record-app-observation",
            "--session-dir", session_dir, "--behavior-id", "panel_slides_in",
            "--then-app", "The details panel slides in from the right edge over 280 ms.", "--app-frames", green_png,
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "record-app-observation",
            "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc",
            "--then-app", "The Add Device sheet slides and fades out smoothly on Escape.", "--app-frames", green_png,
        )

        prep_judges = run_cli_json(
            "autorefine.py", "audit", "prepare",
            "--session-dir", session_dir, "--source-captures", src_caps, "--app-captures", app_caps,
        )
        self.assertNotIn("source_", read_text(prep_judges["jobs"][0]["observe_app_prompt"]))
        self.assertIn(verbatim_quote, read_text(prep_judges["jobs"][0]["judge_1_prompt"]))
        revs = {
            beh_id: rev
            for job in prep_judges["jobs"]
            for beh_id, rev in (job.get("evidence_revisions") or {}).items()
        }

        split_out = run_cli_json(
            "autorefine.py", "audit", "reconcile", "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc",
            "--evidence-revision", revs["sheet_closes_esc"],
            "--judge1-verdict", "implemented", "--judge1-note", "Dismisses cleanly in destination_00.",
            "--judge2-verdict", "missing", "--judge2-note", "Animates instead of instant cut in destination_00 vs source_00.",
            expect_rc=11,
        )
        self.assertEqual(split_out["action"], "rejudge_once")

        run_cli_json(
            "autorefine.py", "audit", "reconcile", "--session-dir", session_dir, "--behavior-id", "sheet_closes_esc",
            "--evidence-revision", revs["sheet_closes_esc"],
            "--judge1-verdict", "implemented", "--judge1-note", "Dismisses cleanly in destination_00.",
            "--judge2-verdict", "missing", "--judge2-note", "Animates instead of instant cut in destination_00 vs source_00.",
            "--tiebreaker-verdict", "implemented", "--tiebreaker-note", "Standard macOS sheet animation in destination_00 implements source_00 close.",
        )
        run_cli_json(
            "autorefine.py", "audit", "reconcile", "--session-dir", session_dir, "--behavior-id", "panel_slides_in",
            "--evidence-revision", revs["panel_slides_in"],
            "--judge1-verdict", "implemented", "--judge1-note", "Panel slides smoothly across destination_00 and destination_01.",
            "--judge2-verdict", "implemented", "--judge2-note", "Confirmed in destination_01 against source_01.",
        )

        pending = run_cli_json("autorefine.py", "session", "check", "--session-dir", session_dir, "--for-wave")
        self.assertGreater(pending["quality_checks_remaining"], 0)
        self.assertEqual(pending["behaviors_remaining"], 0)
        for job in prep_judges["jobs"]:
            for check in job["checks"]:
                payload = json.dumps({"checks": [quality_vote(check)]})
                run_cli_json(
                    "autorefine.py", "audit", "reconcile", "--session-dir", session_dir,
                    "--item-id", check["item_id"], "--judge1-json", payload, "--judge2-json", payload,
                )
        chk_done = run_cli_json("autorefine.py", "session", "check", "--session-dir", session_dir, "--for-wave", expect_rc=10)
        self.assertEqual(chk_done["completion_status"], "complete")

    def _record_defect_divergence_build_report_and_bank_baseline(
        self, conv_repo: str, session_dir: str, map_path: str, green_png: str, red_png: str
    ) -> str:
        run_cli_json(
            "autorefine.py", "defects", "record",
            "--session-dir", session_dir, "--defect-id", "panel_slide",
            "--title", "Inspector panel appears without entrance slide transition",
            "--category", "motion", "--severity", "high", "--status", "fixed",
            "--node-ids", "s1", "--edge-ids", "e1", "--behavior-ids", "panel_slides_in",
            "--source-frame", green_png, "--source-note", "280 ms slide-in",
            "--before-frame", red_png, "--after-frame", green_png,
            "--what-changed", "The device inspector panel now slides and fades in smoothly over 280 ms when selecting a device.",
            "--fix-summary", "Animate inspector constraint and alpha.",
            "--changed-files", "Sources/DevicesViewController.swift",
            "--round-id", "round_01", "--wave", "1",
        )
        banked = run_cli_json("autorefine.py", "session", "bank-baseline", "--session-dir", session_dir)
        baseline_path = banked["baseline_path"]
        self.assertTrue(os.path.isfile(baseline_path))

        run_cli_json(
            "autorefine.py", "session", "record-divergence",
            "--baseline", baseline_path, "--divergence-id", "narrow_toolbar_spacing",
            "--edge-id", "e1", "--defect-id", "panel_slide",
            "--summary", "Toolbar buttons compact spacing at narrow window widths.",
            "--backport-suggestion", "Reduce toolbar gap below 1100 px in the prototype.",
        )

        report_out = run_cli_json("autorefine.py", "report", "build", "--session-dir", session_dir)
        summary_md = read_text(report_out["summary_md"])
        index_html = read_text(report_out["index_html"])
        self.assertNotIn("source_artifact", summary_md)
        self.assertNotIn("destination_app", summary_md)
        self.assertIn("| Source (prototype) | Destination before | Destination after |", summary_md)
        self.assertIn("Back-Port List", summary_md)
        self.assertIn("ar-source-context-script", index_html)
        return baseline_path

    def _resync_after_prototype_edit(
        self,
        conv_repo: str,
        cfg_conv: str,
        proto_html: str,
        baseline_path: str,
        initial_locked_hash: str,
        green_png: str,
    ) -> None:
        write_text(
            proto_html,
            '<!doctype html><link rel="stylesheet" href="tokens.css"><body><h1>Devices v3 Changed</h1></body>\n',
        )
        second_boot = run_cli_json(
            "autorefine.py", "session", "bootstrap",
            "--config", cfg_conv,
            "--runs-root", os.path.join(conv_repo, ".auto-refine", "runs"),
            "--project-path", conv_repo,
            "--product", "Computer",
            "--target", "ComputerMac",
            "--platform", "macOS",
            "--task", "prototype-sync",
            "--mode", "until", "--until", "2026-12-21T11:00:00Z", "--buffer-minutes", "20",
            "--source-path", proto_html, "--source-kind", "prototype",
            "--instruction", "Bring the app up to date.",
            "--now", "2026-12-21T10:00:00Z",
        )
        second_session_dir = second_boot["session_dir"]
        self.assertNotEqual(read_json(second_boot["brief_path"])["source"]["sha256"], initial_locked_hash)
        self.assertTrue(second_boot["incremental_scope"]["has_baseline"])
        self.assertTrue(second_boot["incremental_scope"]["source_changed"])
        self.assertEqual(len(second_boot["incremental_scope"]["divergences"]), 1)

        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-node",
            "--session-dir", second_session_dir, "--node-id", "s0", "--screen", "devices_canvas", "--title", "Devices",
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-edge",
            "--session-dir", second_session_dir, "--edge-id", "e1", "--kind", "launch",
            "--from-node", "entry", "--to-node", "s0", "--status", "pending",
        )
        run_cli_json(
            "autorefine.py", "exploration-map", "upsert-behavior",
            "--session-dir", second_session_dir, "--behavior-id", "panel_v3_delta", "--edge-id", "e1",
            "--title", "Updated v3 header", "--given", "Devices canvas open.", "--when", "App opens.",
            "--then-source", "Displays Devices v3 header.", "--source-frames", green_png,
        )

        chk_cut = run_cli_json(
            "autorefine.py", "session", "check",
            "--session-dir", second_session_dir, "--for-wave", "--now", "2026-12-21T10:45:00Z",
            expect_rc=10,
        )
        self.assertEqual(chk_cut["completion_status"], "incomplete")
        self.assertEqual([beh["behavior_id"] for beh in chk_cut["missing_behaviors"]], ["panel_v3_delta"])

        incomplete_bank = run_cli_json(
            "autorefine.py", "session", "bank-baseline",
            "--session-dir", second_session_dir, "--baseline", baseline_path, "--incomplete",
        )
        self.assertFalse(incomplete_bank["completed"])
        self.assertEqual(len(incomplete_bank["pending_items"]), 1)
        self.assertEqual(incomplete_bank["pending_items"][0]["behavior_id"], "panel_v3_delta")
