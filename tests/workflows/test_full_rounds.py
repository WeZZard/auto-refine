"""Drive whole-map rounds through the controller, audit and report builder."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
import unittest

from _autorefine.audit import prepare_pair_jobs, reconcile_two_judges
from _autorefine.exploration_map import ExplorationMap
from _autorefine.report import build_report, finalize_session
from _autorefine.session import SessionController, SessionIntegrityError, build_initial_state, evaluate_state
from tests.support.builders import SessionBuilder, controller_args, quality_vote
from tests.support.files import make_temp_dir, read_json, read_text, write_json


class FullRoundTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sb = SessionBuilder(make_temp_dir(self))
        self.session = self.sb.paired_session()
        self.graph = ExplorationMap(self.sb.ensure_edge(self.session))
        self.graph.upsert_edge(edge_id="e2", kind="ui_action", from_node="s1", to_node="s0", action="Close panel")
        self.sb.ensure_edge(self.session, "e3")
        for eid in ("e1", "e2", "e3"):
            self.graph.set_review(edge_id=eid, goal="build" if eid == "e1" else "refine",
                                  given="The app is visible.", when="Click the control.", expectation="Show the panel.")
        source = self.sb.png("source", "panel.png")
        self.graph.record_edge_capture(edge_id="e1", slot="source_capture", capture=source)
        self.sb.behavior(self.session, "open", frames=[source])
        self.state_path = os.path.join(self.session, "state.json")
        state, _ = build_initial_state(controller_args("init-state", "--mode", "rounds", "--rounds", "2"),
                                       self.state_path)
        write_json(self.state_path, state)
        self.controller = SessionController(self.state_path)
        self.graph.upsert_journey("panel", "Open and close", ["e1", "e2"])
        self.graph.upsert_journey("menu", "Open menu", ["e3"])

    def claim(self, *journeys: str, task_id: str = "t1", **kwargs) -> dict:
        return self.graph.update_tasks("claim-task", task_id=task_id, agent_name="Builder", agent_id="a1",
                                       journey_ids=list(journeys), **kwargs)

    def submit(self, task: dict, *journeys: str) -> dict:
        results = {j: {"outcome": "unchanged", "summary": "Existing implementation matches the source."}
                   for j in journeys}
        return self.graph.update_tasks("submit-task", task_id=task["task_id"], agent_id="a1",
                                       claim_id=task["claim_id"], results=results)

    def attach(self, build="b1", journeys=("panel", "menu")) -> None:
        self.submit(self.claim(*journeys), *journeys)
        self.graph.update_tasks("attach-build", build_id=build)

    def verify(self, jid: str, step: int, *, fail=False, folder=None, mismatch=False) -> None:
        b = self.graph.load()["builds"][-1]
        eid = next(j for j in b["journeys"] if j["id"] == jid)["edge_ids"][step - 1]
        app = self.sb.png(folder or f"{b['id']}-{jid}-{step}", eid + ".png", color="blue")
        inputs = dict(session_dir=self.session, edge_id=eid, app_captures_dir=os.path.dirname(app),
                      build_id=b["id"], journey_id=jid, step=step)
        plan = prepare_pair_jobs(**inputs)
        job = plan["jobs"][0]
        graph = ExplorationMap(self.graph.path, scope=plan["scope"])
        selector = {"behavior_id": "open"} if eid == "e1" else {"edge_id": eid}
        graph.record_app_observation(**selector, then_app="The panel opens.", app_frames=job["app_frames"])
        plan = prepare_pair_jobs(**inputs)
        job = plan["jobs"][0]
        for check in job["checks"]:
            verdict = "FRAME MISMATCH" if mismatch else "FAIL" if fail else "PASS"
            payload = json.dumps({"checks": [quality_vote(check, verdict)]})
            reconcile_two_judges(map_path=self.graph.path, jobs_root=plan["jobs_root"], item_id=check["item_id"],
                                 judge1_json=payload, judge2_json=payload)
            if mismatch:
                return
        if eid == "e1":
            verdict = json.dumps({
                "behavior_id": "open", "evidence_revision": job["evidence_revisions"]["open"],
                "verdict": "implemented",
                "note": f"The panel in {os.path.basename(job['app_frames'][-1])} matches "
                        f"the panel in {os.path.basename(job['source_frames'][-1])}.",
            })
            self.sb.reconcile(self.session, "open", jobs_root=plan["jobs_root"], judge1_json=verdict, judge2_json=verdict)

    def report(self) -> dict:
        report = build_report(session_dir=self.session, stitch_videos=False)
        html = read_text(report["index_html"])
        self.assertIn("2 paths · 3 steps", read_text(report["summary_md"]))
        return json.JSONDecoder().raw_decode(html.split("const MODEL = ", 1)[1])[0]

    def test_automatically_counts_a_full_build_once_and_discovers_more_next_time(self) -> None:
        self.attach()
        self.verify("panel", 1)
        self.verify("menu", 1)
        self.assertFalse(read_json(self.state_path)["rounds"])
        self.verify("panel", 2)
        self.assertEqual(len(read_json(self.state_path)["rounds"]), 1)
        state = self.controller.reconcile_progress()
        self.assertTrue(state["journey_progress"]["current_coverage"])
        # Simulate interruption after the map commit but before updating progress.
        write_json(self.state_path, {**state, "rounds": []})
        self.assertEqual(self.controller.reconcile_progress()["rounds"], state["rounds"])
        self.graph.upsert_journey("repeat", "Open twice", ["e1", "e2", "e1"])
        self.assertFalse(self.controller.reconcile_progress()["journey_progress"]["current_coverage"])
        self.assertEqual(self.graph.list_journeys(unclaimed=True)["journeys"][0]["journey_id"], "repeat")
        self.attach("b2", ("panel", "menu", "repeat"))
        self.verify("menu", 1)
        model = self.report()
        first, second = model["rounds"]
        self.assertEqual((first["step_count"], second["step_count"]), (3, 6))
        self.assertEqual((first["status"], second["status"]), ("passed", "in_progress"))
        self.assertEqual(model["stats"]["paths_passed"], 1)
        self.assertEqual([p["path_id"] for p in model["paths"]], ["panel", "menu", "repeat"])
        self.assertEqual(second["step_results"]["panel:2"]["status"], "pending")
        self.assertEqual(model["paths"][0]["evaluation_iterations"], 1)

    def test_failing_a_journey_requires_repair_and_a_fresh_full_verification(self) -> None:
        self.attach()
        self.verify("panel", 1)
        self.verify("panel", 2, fail=True)
        self.verify("menu", 1)
        self.assertEqual([j["journey_id"] for j in self.graph.list_journeys(unclaimed=True)["journeys"]], ["panel"])
        self.attach("b2", ("panel",))
        self.verify("panel", 1)
        self.verify("panel", 2)
        self.assertFalse(self.controller.reconcile_progress()["rounds"])
        self.verify("menu", 1)
        self.assertEqual(len(read_json(self.state_path)["rounds"]), 1)
        self.assertEqual(self.graph.list_journeys(journey_id="panel")["evaluation_iterations"], 2)
        self.assertEqual(self.graph.list_journeys(journey_id="menu")["implementation_iterations"], 1)
        model = self.report()
        self.assertEqual(len(model["rounds"]), 1)
        self.assertEqual(model["rounds"][0]["step_results"]["menu:1"]["attempts"], 2)
        self.assertEqual(model["rounds"][0]["builds"][0]["failed"], 1)

    def test_shared_prefix_and_repeated_steps_have_independent_evidence(self) -> None:
        self.graph.upsert_journey("menu", "Open twice", ["e1", "e2", "e1", "e2", "e3"])
        self.attach()
        self.verify("panel", 1)
        self.verify("menu", 1, fail=True)
        self.verify("menu", 2)
        self.verify("menu", 3)
        cases = self.graph.load()["builds"][0]["cases"]
        self.assertEqual([cases[k]["status"] for k in ("panel:1", "menu:1", "menu:3")], ["passed", "failed", "passed"])
        with self.assertRaisesRegex(ValueError, "already used"):
            prepare_pair_jobs(session_dir=self.session, build_id="b1", journey_id="menu", step=4,
                              app_captures_dir=os.path.join(self.sb.root, "b1-menu-2"))

    def test_partial_delivery_reassignment_and_stale_receipts(self) -> None:
        first = self.claim("panel", "menu")
        with self.assertRaisesRegex(ValueError, "already claimed"):
            self.claim("menu", task_id="t2")
        receipt = self.submit(first, "menu")
        self.assertEqual(self.submit(first, "menu"), receipt)
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            self.submit(first, "panel")
        with self.assertRaisesRegex(ValueError, "Missing implementation"):
            self.graph.update_tasks("attach-build", build_id="b1")
        old = self.claim("panel")
        new = self.claim("panel", replace_claim=old["claim_id"])
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.submit(old, "panel")
        self.graph.set_review(edge_id="e2", goal="refine", given="Panel", when="Click", expectation="Updated")
        with self.assertRaisesRegex(ValueError, "Requirements changed"):
            self.submit(new, "panel")
        self.controller.reconcile_progress("2099-01-01T00:00:00+00:00", stale_after=60)
        self.assertEqual(self.graph.update_tasks("list-tasks")["tasks"], [])
        self.assertEqual(self.graph.list_journeys(journey_id="menu")["implementation_iterations"], 1)

    def test_invalid_paths_legacy_commands_and_unscoped_audits_are_blocked(self) -> None:
        for ids in ([], ["e0"], ["unknown"], ["e1", "e3"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.graph.upsert_journey("bad", "Bad", ids)
        with self.assertRaises(SessionIntegrityError):
            self.controller.start_round(controller_args("start-round", "--round-id", "r1"))
        with self.assertRaises(SessionIntegrityError):
            self.controller.record_round(controller_args("record-round", "--round-id", "r1", "--status", "pass"))
        self.attach()
        with self.assertRaisesRegex(ValueError, "build-id"):
            prepare_pair_jobs(session_dir=self.session, edge_id="e1", app_captures_dir=self.session)

    def test_open_defect_or_unbound_evidence_blocks_milestone(self) -> None:
        self.attach()
        defects = self.sb.defects_path(self.session)
        write_json(defects, {"defects": [{"defect_id": "clipped", "status": "open", "edge_ids": ["e1"]}]})
        self.verify("panel", 1)
        self.verify("menu", 1)
        self.verify("panel", 2)
        state = self.controller.reconcile_progress()
        self.assertEqual(state["journey_progress"]["open_defect_ids"], ["clipped"])
        self.assertEqual(state["rounds"], [])
        data = self.graph.load()
        review = data["builds"][0]["cases"]["panel:1"]["edge"]["review"]
        original = review["final_capture_token"]
        review["final_capture_token"] = "wrong"
        self.graph.save(data)
        write_json(defects, {"defects": []})
        self.assertEqual(self.controller.reconcile_progress()["rounds"], [])
        review["final_capture_token"] = original
        self.graph.save(data)
        self.assertEqual(len(self.controller.reconcile_progress()["rounds"]), 1)

    def test_invalid_evidence_is_retried_without_an_evaluation(self) -> None:
        self.attach()
        self.verify("menu", 1, folder="bad", mismatch=True)
        menu = self.graph.list_journeys(journey_id="menu")
        self.assertEqual(menu["evaluation_iterations"], 0)
        self.assertEqual(menu["attempts"][0]["steps"][0]["attempts"][0]["status"], "invalid")
        self.verify("menu", 1, folder="fresh")
        self.assertEqual(self.graph.list_journeys(journey_id="menu")["evaluation_iterations"], 1)
        self.assertEqual(self.report()["rounds"][0]["step_results"]["menu:1"]["attempts"], 2)

    def test_shared_checkout_serializes_edits_but_allows_interleaved_evidence(self) -> None:
        self.graph.upsert_journey("menu", "Open twice", ["e1", "e2", "e3"])

        def compete(i):
            try:
                return self.claim("panel", task_id=f"p{i}")
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            owners = [result for result in pool.map(compete, range(4)) if result]
            self.assertEqual(len(owners), 1)
            with self.assertRaisesRegex(ValueError, "Worktree .* in use"):
                self.claim("menu", task_id="t2")
            self.submit(owners[0], "panel")
            second = self.claim("menu", task_id="t2")
            self.submit(second, "menu")
            self.graph.update_tasks("attach-build", build_id="b1")
            futures = [pool.submit(self.verify, journey, 1) for journey in ("panel", "menu")]
            for future in futures:
                future.result()
        data = self.graph.load()
        self.assertEqual(set(data["builds"][0]["cases"]), {"panel:1", "menu:1"})
        self.assertEqual(self.graph.summarize_quality(data)["passed"], 4)
        self.assertEqual(self.graph.summarize_quality(data)["remaining"], 3)

    def test_late_discovery_prevents_premature_credit_and_preserves_existing_work(self) -> None:
        self.attach()
        self.verify("menu", 1)
        self.verify("panel", 1)
        self.graph.upsert_journey("long", "And another", ["e1", "e2", "e3"])
        self.verify("panel", 2)
        self.assertEqual(self.controller.reconcile_progress()["rounds"], [])
        self.attach("b2", ("long",))
        self.assertEqual(self.graph.load()["builds"][-1]["round_id"], "r1")
        self.assertEqual(self.graph.list_journeys(journey_id="panel")["implementation_iterations"], 1)
        with self.assertRaisesRegex(ValueError, "current integrated build"):
            prepare_pair_jobs(session_dir=self.session, build_id="b1", journey_id="panel", step=1,
                              app_captures_dir=self.session)

    def test_one_discovery_pass_per_iteration_and_full_target_completion(self) -> None:
        cursor = os.path.join(self.session, "source", "discovery.json")
        write_json(cursor, {"iteration": 1, "phase": "discovering"})
        with self.assertRaisesRegex(ValueError, "discovery pass"):
            self.claim("menu")
        for number in (1, 2):
            write_json(cursor, {"iteration": number, "phase": "discovered"})
            self.attach(f"b{number}")
            self.verify("menu", 1)
            self.verify("panel", 1)
            self.verify("panel", 2)
            with self.assertRaisesRegex(ValueError, "discovery pass"):
                self.claim("menu")
        state = self.controller.reconcile_progress()
        result = evaluate_state(state, None, for_wave=True, session_dir=self.session)
        self.assertEqual((result["passed_rounds"], result["completion_status"]), (2, "complete"))
        self.assertEqual(self.graph.list_journeys(journey_id="panel")["verified_iterations"], 2)

    def test_finalize_preserves_partial_progress_and_releases_unfinished_work(self) -> None:
        self.claim("panel")
        result = finalize_session(self.state_path, now=None, serve=False, host="127.0.0.1", port=None)
        self.assertNotEqual(result["completion_status"], "complete")
        self.assertFalse(self.graph.update_tasks("list-tasks")["tasks"])
        self.assertEqual(read_json(self.state_path)["rounds"], [])
        self.assertEqual(self.report()["rounds"][0]["status"], "deferred")
        with self.assertRaisesRegex(ValueError, "finalized"):
            self.claim("menu")

    def test_uncovered_edges_block_assignment_and_replay_includes_setup(self) -> None:
        self.graph.upsert_journey("panel", "Close panel", ["e2"])
        self.assertEqual(self.graph.summarize()["uncovered_edge_ids"], ["e1"])
        with self.assertRaisesRegex(ValueError, "uncovered"):
            self.claim("panel")
        self.graph.upsert_journey("another", "Open panel", ["e1"])
        journey = self.graph.list_journeys(journey_id="panel")
        self.assertEqual([edge["id"] for edge in journey["setup"]], ["e0", "e1"])
        self.assertEqual([edge["id"] for edge in journey["steps"]], ["e2"])
        self.assertEqual(self.graph.list_journeys(limit=1, offset=1)["journeys"][0]["journey_id"], "menu")

    def test_open_shared_defect_can_be_assigned_to_a_passing_journey(self) -> None:
        self.attach()
        self.verify("panel", 1)
        self.verify("panel", 2)
        write_json(self.sb.defects_path(self.session), {"defects": [
            {"defect_id": "common", "status": "open", "behavior_ids": ["open"], "edge_ids": ["e3"]},
        ]})
        self.verify("menu", 1, fail=True)
        self.assertEqual(self.graph.list_journeys(unclaimed=True)["total"], 2)
        self.attach("b2", ("panel", "menu"))
        self.assertFalse(self.graph.load()["builds"][-1]["outcomes"])
        self.assertFalse(self.controller.reconcile_progress()["rounds"])

    def test_reusing_a_build_id_and_substituting_final_evidence_are_rejected(self) -> None:
        self.attach()
        self.verify("menu", 1, fail=True)
        self.submit(self.claim("menu"), "menu")
        with self.assertRaisesRegex(ValueError, "fresh build ID"):
            self.graph.update_tasks("attach-build", build_id="b1")
        with self.assertRaisesRegex(ValueError, "automatically"):
            self.graph.record_edge_capture(edge_id="e3", slot="final_capture", capture="unreviewed.png")
        with self.assertRaisesRegex(ValueError, "automatically"):
            self.graph.set_edge_status("e3", "passed")

    def test_metadata_precedes_live_discovery_without_creating_synthetic_rounds(self) -> None:
        data = self.graph.load()
        data.pop("journeys")
        self.graph.save(data)
        write_json(os.path.join(self.session, "source", "metadata.json"), {"entry": "demo", "reset": "standard"})
        self.assertEqual(self.controller.reconcile_progress()["journey_progress"]["phase"], "discover")
        with self.assertRaises(SessionIntegrityError):
            self.controller.start_round(controller_args("start-round", "--round-id", "r1"))
        report = build_report(session_dir=self.session, stitch_videos=False)
        self.assertEqual(report["stats"]["rounds_total"], 0)

    def test_thousand_journeys_are_paged_and_belong_to_one_integrated_build(self) -> None:
        data = self.graph.load()
        panel, menu = data["journeys"]
        data["journeys"] = [{**(panel if i % 2 else menu), "id": f"j{i:04}"} for i in range(1000)]
        self.graph.save(data)
        self.assertEqual(self.graph.list_journeys(limit=10, offset=990)["journeys"][-1]["journey_id"], "j0999")
        for batch in range(10):
            rows = self.graph.list_journeys(unclaimed=True, limit=100)
            self.assertEqual(rows["total"], 1000 - 100 * batch)
            ids = [row["journey_id"] for row in rows["journeys"]]
            self.submit(self.claim(*ids, task_id=f"t{batch}"), *ids)
        result = self.graph.update_tasks("attach-build", build_id="b1")
        self.assertEqual(result["journey_count"], 1000)
        self.assertEqual(result["round_id"], "r1")
        self.assertFalse(self.controller.reconcile_progress()["rounds"])
        report = build_report(session_dir=self.session, stitch_videos=False)
        model = json.JSONDecoder().raw_decode(read_text(report["index_html"]).split("const MODEL = ", 1)[1])[0]
        self.assertEqual(len(model["rounds"]), 1)
        self.assertEqual(model["rounds"][0]["step_count"], 1500)
