"""Quality and source fidelity decisions on the same destination recordings."""

from __future__ import annotations

import json
import os
import unittest
from typing import Any

from _autorefine.audit import prepare_pair_jobs, reconcile_two_judges
from _autorefine.exploration_map import ExplorationMap
from _autorefine.session import SessionPacer
from _autorefine.slicer import RunManifestStore
from tests.support.builders import SessionBuilder, quality_vote
from tests.support.files import make_temp_dir, read_json, read_text, write_json


class DestinationReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sb = SessionBuilder(make_temp_dir(self))
        self.session = self.sb.paired_session(instructions=["Refine the inspector."])
        self.graph = ExplorationMap(self.sb.ensure_edge(self.session))
        self.requirements = dict(edge_id="e1", goal="refine", given="A device is visible.", when="Click the device.",
                                 expectation="Slide in smoothly. Show the full device name and role.")
        self.graph.set_review(**self.requirements)
        self.src, self.app = self.sb.capture_dirs()

    def prepare(self, **kwargs: Any) -> dict[str, Any]:
        return prepare_pair_jobs(session_dir=self.session, app_captures_dir=self.app, **kwargs)["jobs"][0]

    def observe(self, job: dict[str, Any]) -> None:
        self.graph.record_app_observation(
            edge_id="e1", then_app="The inspector shows the name and role.", app_frames=job["app_frames"],
        )

    def ready(self) -> dict[str, Any]:
        self.observe(self.prepare())
        return self.prepare()

    def reconcile(self, check: dict[str, Any], first: str, second: str, tie: str | None = None) -> dict[str, Any]:
        return reconcile_two_judges(
            map_path=self.graph.path, item_id=check["item_id"],
            judge1_json=json.dumps(quality_vote(check, first)), judge2_json=json.dumps(quality_vote(check, second)),
            tiebreaker_json=json.dumps(quality_vote(check, tie)) if tie else None,
        )

    def test_goal_changes_the_judgment_without_exposing_it_to_the_observer(self) -> None:
        job = self.ready()
        observer = read_text(job["observe_app_prompt"])
        self.assertNotIn("Slide in smoothly", observer)
        self.assertNotIn("Refine", observer)
        self.assertEqual(job["source_frame_count"], 0)
        self.assertNotIn("source_", read_text(job["judge_1_prompt"]))
        self.sb.pass_quality(self.session)
        self.assertEqual(SessionPacer.evaluate_completion(self.session)["completion_status"], "complete")
        self.assertEqual(self.graph.summarize()["behaviors"]["total"], 0)

        self.graph.record_edge_capture(edge_id="e1", slot="source_capture", capture=os.path.join(self.src, "e1.png"))
        self.graph.set_review(**{**self.requirements, "goal": "sync"})
        self.sb.behavior(self.session, "workers", frames=[os.path.join(self.src, "e1.png")],
                         given="The source list is visible.", when="Select the prototype device.",
                         then_source="The panel shows a four-worker limit.")
        waiting = self.prepare()
        self.assertEqual(read_text(waiting["observe_app_prompt"]), observer)
        self.assertIsNone(waiting["judge_1_prompt"])
        self.sb.observation(self.session, "workers", frames=waiting["app_frames"])
        mixed = self.prepare()
        self.assertIn("four-worker limit", read_text(mixed["judge_1_prompt"]))
        self.assertIn("product maturity", read_text(mixed["judge_2_prompt"]))
        self.assertNotEqual(job["checks"][0]["evidence_revision"], mixed["checks"][0]["evidence_revision"])
        self.sb.pass_quality(self.session)
        self.assertEqual(SessionPacer.evaluate_completion(self.session)["completion_status"], "incomplete")
        with self.assertRaisesRegex(ValueError, "quality verdict"):
            self.sb.reconcile(self.session, "workers", judge1_verdict="PASS", judge2_verdict="PASS",
                              judge1_note="destination_00", judge2_note="destination_00")
        verdict = {
            "behavior_id": "workers", "verdict": "missing",
            "evidence_revision": mixed["evidence_revisions"]["workers"],
            "note": f"The worker limit in {os.path.basename(mixed['source_frames'][-1])} "
                    f"is absent in {os.path.basename(mixed['app_frames'][-1])}.",
            "annotations": [{"x": .65, "y": .4, "w": .3, "h": .1, "label": "Missing limit", "side": "after"}],
        }
        for invalid in ({"note": "Missing in destination_00 vs source_00."},
                        {"note": verdict["note"].replace("destination_00_", "app_00_")}, {"annotations": []}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.sb.reconcile(self.session, "workers", judge1_json=json.dumps({**verdict, **invalid}),
                                  judge2_json=json.dumps(verdict))
        self.sb.reconcile(self.session, "workers", judge1_json=json.dumps(verdict), judge2_json=json.dumps(verdict))
        summary = self.graph.summarize()
        self.assertEqual(summary["quality"]["remaining"], 0)
        self.assertEqual(summary["behaviors"]["remaining_count"], 1)
        self.assertEqual(SessionPacer.evaluate_completion(self.session)["completion_status"], "incomplete")

        self.graph.set_review(**self.requirements)
        refined = self.ready()
        self.assertEqual(refined["goal"], "refine")
        self.assertEqual(refined["behavior_ids"], [])
        self.assertNotIn("four-worker limit", read_text(refined["judge_1_prompt"]))
        self.sb.pass_quality(self.session)
        self.assertEqual(SessionPacer.evaluate_completion(self.session)["completion_status"], "complete")

    def test_restaging_an_observation_updates_citations_without_modifying_saved_evidence(self) -> None:
        staged = self.prepare()["app_frames"][0]
        legacy = os.path.join(os.path.dirname(staged), "app_00_settled.png")
        os.rename(staged, legacy)
        self.graph.record_app_observation(
            edge_id="e1", then_app="The name is visible in app_00_settled.png.", app_frames=[legacy],
        )
        job = self.prepare()
        self.assertEqual(job["phase"], "ready_for_judges")
        self.assertTrue(os.path.isfile(legacy))
        original = self.graph.find_edge(self.graph.load(), "e1")["review"]["app_observation"]
        self.assertIn("app_00_settled.png", original["then_app"])
        for prompt in ("judge_1_prompt", "judge_2_prompt"):
            text = read_text(job[prompt])
            self.assertIn("The name is visible in destination_00_settled.png.", text)
            self.assertNotIn("app_00_settled.png", text)
        self.sb.pass_quality(self.session)

    def test_observer_must_cite_staged_frames_even_when_raw_pixels_match(self) -> None:
        job = self.prepare()
        self.graph.record_app_observation(
            edge_id="e1", then_app="The inspector opens.", app_frames=[os.path.join(self.app, "e1.png")],
        )
        self.assertIsNone(self.prepare()["judge_1_prompt"])
        self.observe(job)
        self.assertIsNotNone(self.prepare()["judge_1_prompt"])

    def test_missing_source_evidence_cannot_downgrade_a_comparison(self) -> None:
        self.graph.set_review(**{**self.requirements, "goal": "build"})
        with self.assertRaisesRegex(ValueError, "Missing source behaviors"):
            self.prepare()
        self.assertEqual(self.graph.summarize()["behaviors"]["unrecorded_source_edges"], ["e1"])
        self.sb.behavior(self.session, "workers", frames=[os.path.join(self.src, "e1.png")])
        with self.assertRaisesRegex(ValueError, "source frames"):
            self.prepare()
        self.assertEqual(self.graph.summarize()["behaviors"]["remaining_count"], 1)
        self.assertEqual(self.prepare(source_captures_dir=self.src)["source_frame_count"], 1)

    def test_quality_split_freezes_findings_and_keeps_the_defect_open(self) -> None:
        interaction, visual = self.ready()["checks"]
        self.reconcile(interaction, "PASS", "PASS")
        split = self.reconcile(visual, "PASS", "FAIL")
        self.assertEqual(split["action"], "rejudge_once")
        changed = quality_vote(visual)
        changed["findings"][0]["note"] = "Different frame finding."
        with self.assertRaisesRegex(ValueError, "cannot be altered"):
            reconcile_two_judges(
                map_path=self.graph.path, item_id=visual["item_id"], judge1_json=json.dumps(changed),
                judge2_json=json.dumps(quality_vote(visual, "FAIL")), tiebreaker_json=json.dumps(quality_vote(visual)),
            )
        result = self.reconcile(visual, "PASS", "FAIL", "FAIL")
        self.assertEqual(result["final_status"], "FAIL")
        self.assertEqual(result["annotations"][0]["label"], "Clipped title")
        self.assertEqual(len(result["judges"]), 3)
        self.assertEqual(result["judges"][1]["findings"][0]["frame"], visual["frames"][0])
        self.assertEqual(self.graph.summarize()["quality"]["remaining"], 1)
        with self.assertRaisesRegex(ValueError, "quality checks"):
            self.graph.set_edge_status("e1", "passed")
        edge = self.graph.find_edge(self.graph.load(), "e1")
        with self.assertRaisesRegex(ValueError, "quality checks"):
            self.graph.upsert_edge(edge_id="e1", kind=edge["kind"], from_node=edge["from"],
                                   to_node=edge["to"], status="passed")
        with self.assertRaisesRegex(ValueError, "tiebreaker"):
            self.reconcile(visual, "PASS", "FAIL", "PASS")

    def test_mismatch_requires_a_fresh_observation_and_invalidates_sibling_checks(self) -> None:
        interaction, visual = self.ready()["checks"]
        self.reconcile(interaction, "PASS", "PASS")
        self.reconcile(visual, "PASS", "FAIL")
        result = self.reconcile(visual, "PASS", "FAIL", "FRAME MISMATCH")
        self.assertEqual(result["action"], "recapture_required")
        self.assertEqual(self.graph.summarize()["quality"]["passed"], 0)
        with self.assertRaisesRegex(ValueError, "fresh destination capture"):
            self.prepare()
        self.sb.png("app", "e1.png", color="blue")
        again = self.prepare()
        self.assertIsNone(again["judge_1_prompt"])
        self.observe(again)
        refreshed = self.prepare()
        self.assertNotEqual(interaction["evidence_revision"], refreshed["checks"][0]["evidence_revision"])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.reconcile(interaction, "PASS", "PASS")

    def test_expectations_and_observation_changes_reject_old_votes(self) -> None:
        job = self.ready()
        before = job["checks"][0]
        self.graph.set_review(**{**self.requirements, "expectation": "The device limit must be visible."})
        with self.assertRaisesRegex(ValueError, "stale"):
            self.reconcile(before, "PASS", "PASS")
        self.assertIsNone(self.prepare()["judge_2_prompt"])
        self.observe(self.prepare())
        changed = self.prepare()
        self.assertNotEqual(before["evidence_revision"], changed["checks"][0]["evidence_revision"])
        with self.assertRaisesRegex(ValueError, "stale"):
            self.reconcile(before, "PASS", "PASS")

    def test_check_requires_exact_type_frames_and_labeled_defect_evidence(self) -> None:
        visual = self.ready()["checks"][-1]
        for invalid in ({"check_type": "continuity_check"}, {"findings": []}, {"note": "destination_99.png"},
                        {"item_id": "unknown"}, {"behavior_id": "e1"}, {"verdict": "implemented"}, {"verdict": "FAIL", "annotations": []}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                reconcile_two_judges(
                    map_path=self.graph.path, item_id=visual["item_id"],
                    judge1_json=json.dumps({**quality_vote(visual), **invalid}),
                    judge2_json=json.dumps(quality_vote(visual)),
                )
        self.assertEqual(self.graph.summarize()["quality"]["passed"], 0)

    def test_two_edges_in_one_request_only_use_source_evidence_where_assigned(self) -> None:
        self.sb.ensure_edge(self.session, "e2")
        self.sb.png("app", "e2.png", color="blue")
        self.graph.set_review(**{**self.requirements, "edge_id": "e2", "goal": "build"})
        source = self.sb.png("source", "panel.png", color="red")
        self.graph.record_edge_capture(edge_id="e2", slot="source_capture", capture=source)
        self.sb.behavior(self.session, "show_limit", edge_id="e2", frames=[source])
        plan = prepare_pair_jobs(session_dir=self.session, app_captures_dir=self.app)
        refine, build = plan["jobs"]
        self.assertEqual([j["goal"] for j in plan["jobs"]], ["refine", "build"])
        self.assertFalse(refine["source_frame_count"])
        self.assertEqual(build["source_frame_count"], 1)
        self.assertEqual(self.graph.summarize()["behaviors"]["total"], 1)
        self.observe(refine)
        self.sb.observation(self.session, "show_limit", frames=build["app_frames"])
        plan = prepare_pair_jobs(session_dir=self.session, app_captures_dir=self.app)
        self.sb.pass_quality(self.session, "e1")
        self.sb.pass_quality(self.session, "e2")
        verdict = {
            "behavior_id": "show_limit", "evidence_revision": plan["jobs"][1]["evidence_revisions"]["show_limit"],
            "verdict": "implemented", "note": "The native sheet in destination_00_settled.png preserves the limit in source_00_panel.png.",
        }
        bundle = json.dumps({"checks": [quality_vote(c) for c in plan["jobs"][1]["checks"]], "verdicts": [verdict]})
        self.sb.reconcile(self.session, "show_limit", judge1_json=bundle, judge2_json=bundle)
        self.assertEqual(SessionPacer.evaluate_completion(self.session)["completion_status"], "complete")
        from _autorefine.report import build_report
        report = build_report(session_dir=self.session)
        for key in ("summary_md", "index_html"):
            text = read_text(report[key])
            self.assertIn("preserves the limit", text)
            self.assertIn("Build Quality and Source Fidelity", text)

    def test_changed_staged_frame_blocks_judgment_until_repaired(self) -> None:
        job = self.ready()
        visual = job["checks"][-1]
        self.sb.png(job["app_frames"][-1], color="red")
        with self.assertRaisesRegex(ValueError, "Staged judge evidence"):
            self.reconcile(visual, "PASS", "PASS")
        self.prepare()
        self.reconcile(visual, "PASS", "PASS")

    def test_inconclusive_quality_vote_does_not_grant_a_second_tiebreaker(self) -> None:
        check = self.ready()["checks"][0]
        self.reconcile(check, "PASS", "FAIL")
        result = self.reconcile(check, "PASS", "FAIL", "inconclusive")
        self.assertEqual(result["final_status"], "unresolved")
        with self.assertRaisesRegex(ValueError, "tiebreaker"):
            self.reconcile(check, "PASS", "FAIL", "PASS")
        self.assertEqual(self.graph.summarize()["quality"]["passed"], 0)

    def test_native_plan_preserves_overlap_and_probe_milestones_and_rejects_edits(self) -> None:
        store = RunManifestStore(self.sb.path("run-1"))
        store.record_case({"case_id": "device-open", "raw_case_id": "e1", "exit_code": 0})
        store.record_integrity_check("device-open", check_key="inputs_check_passed")
        items = []
        for suffix, indices in (("window_1", [3, 4]), ("window_2", [4, 5]), ("visual", [5])):
            frames = []
            for i in indices:
                path = self.sb.png("run-1", "slices", "device-open", suffix, f"frame_{i:05d}.png")
                frames.append({"frame_index": i, "path": path})
            items.append({
                "item_id": "device-open:" + suffix, "case_id": "device-open", "frame_count": len(frames),
                "check_type": "visual_check" if suffix == "visual" else "continuity_check", "frames": frames,
                "milestones": [{"category": "touch", "nearest_frame": os.path.basename(frames[0]["path"])}],
            })
        plan_path = self.sb.path("run-1", "audit_plan.json")
        write_json(plan_path, {"jobs": [{"items": items}]})
        options = dict(session_dir=self.session, app_run_dir=store.run_dir)
        first = prepare_pair_jobs(**options)["jobs"][0]
        self.assertEqual(first["app_frame_count"], 3)
        self.observe(first)
        job = prepare_pair_jobs(**options)["jobs"][0]
        _, start, end, settled = job["checks"]
        self.assertEqual(start["frames"][-1], end["frames"][0])
        self.assertEqual(end["milestones"][0]["nearest_frame"], end["frames"][0])
        self.assertEqual(settled["frames"], [end["frames"][-1]])
        self.assertNotIn("device-open", read_text(job["observe_app_prompt"]))
        self.assertIn("touch", read_text(job["judge_1_prompt"]))
        modified = read_json(plan_path)
        modified["jobs"][0]["items"][0]["milestones"][0]["category"] = "gesture"
        write_json(plan_path, modified)
        with self.assertRaisesRegex(ValueError, "audit plan changed"):
            self.reconcile(start, "PASS", "PASS")
