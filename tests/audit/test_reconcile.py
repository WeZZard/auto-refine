"""Unit tests for fail-closed two-judge reconciliation, tiebreakers, and annotations."""

from __future__ import annotations

import json
import os
import threading
import unittest
from unittest import mock

from _autorefine.audit import PairedAuditCoordinator
from _autorefine.ledgers import BehaviorLedger
from _autorefine.session import evaluate_state, record_round_state
from tests.support.builders import SessionBuilder, controller_args
from tests.support.files import make_temp_dir, read_json, write_text


class ReconcileTests(unittest.TestCase):
    def test_reconcile_requires_job_observation_and_evidence(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])

        with self.assertRaisesRegex(ValueError, "no prepared pair_audit_jobs plan"):
            sb.reconcile(sdir, "b1", judge1_verdict="implemented", judge2_verdict="implemented")

        sb.prepare(sdir, src_caps, app_caps)
        with self.assertRaisesRegex(ValueError, "judge prompts were not emitted yet"):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="app_00",
                judge2_verdict="implemented",
                judge2_note="app_00",
            )

        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        with self.assertRaisesRegex(ValueError, "non-empty evidence note"):
            sb.reconcile(sdir, "b1", judge1_verdict="implemented", judge2_verdict="implemented")
        with self.assertRaisesRegex(ValueError, "must cite concrete frame"):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Matches expectations.",
                judge2_verdict="implemented",
                judge2_note="Looks right.",
            )

        beh = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertEqual(beh["status"], "pending")

    def test_split_verdict_reopens_behavior(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        proto = write_text(sb.path("repo", "p.html"), "<h1>Hi</h1>")
        boot = sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build macOS app.",
        )
        sdir = boot["session_dir"]
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        ok = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Matches source_00 and app_00.",
            judge2_verdict="implemented",
            judge2_note="Confirmed in app_00.",
        )
        self.assertEqual(ok["final_status"], "implemented")
        record_round_state(
            boot["state_path"],
            controller_args(
                "record-round",
                "--session-dir", sdir,
                "--wave", "1",
                "--round-id", "r1",
                "--status", "pass",
                "--duration-sec", "30",
            ),
        )

        # Round 2 regression pass with a fresh blind observation and newly prepared evidence revision.
        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="Round 2 regression capture.")
        sb.prepare(sdir, src_caps, app_caps)
        split = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Looks ok in app_00.",
            judge2_verdict="missing",
            judge2_note="Missing in app_00.",
        )
        self.assertEqual(split["action"], "rejudge_once")
        self.assertEqual(split["final_status"], "under_review")
        self.assertTrue(os.path.isfile(split["tiebreaker_prompt"]))

        b_state = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertNotEqual(b_state["status"], "implemented")
        ev = evaluate_state(read_json(boot["state_path"]), for_wave=True, session_dir=sdir)
        self.assertEqual(ev["action"], "continue")

    def test_inconclusive_tiebreaker_marks_unresolved(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Looks ok in app_00.",
            judge2_verdict="missing",
            judge2_note="Missing in app_00.",
        )
        tb = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Looks ok in app_00.",
            judge2_verdict="missing",
            judge2_note="Missing in app_00.",
            tiebreaker_verdict="inconclusive",
            tiebreaker_note="Ambiguous in app_00.",
        )
        self.assertEqual(tb["action"], "recorded_after_tiebreaker")
        self.assertEqual(tb["final_status"], "unresolved")
        beh = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertEqual(beh["status"], "unresolved")

    def test_second_tiebreaker_is_rejected(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="app_00",
            judge2_verdict="missing",
            judge2_note="app_00",
        )
        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="app_00",
            judge2_verdict="missing",
            judge2_note="app_00",
            tiebreaker_verdict="inconclusive",
            tiebreaker_note="app_00",
        )

        with self.assertRaisesRegex(ValueError, "not awaiting a tiebreaker"):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="app_00",
                judge2_verdict="missing",
                judge2_note="app_00",
                tiebreaker_verdict="implemented",
                tiebreaker_note="app_00",
            )

    def test_reconcile_keeps_annotations(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        j1_payload = json.dumps(
            {
                "behavior_id": "b1",
                "evidence_revision": rev,
                "verdict": "missing",
                "note": "Panel absent in app_00.png compared with source_00.png.",
                "annotations": [{"x": 0.6, "y": 0.1, "w": 0.35, "h": 0.8, "label": "Missing inspector", "side": "both"}],
            }
        )
        j2_payload = json.dumps(
            {
                "behavior_id": "b1",
                "evidence_revision": rev,
                "verdict": "missing",
                "note": "No inspector rendered in app_00.png.",
                "annotations": [{"x": 0.6, "y": 0.1, "w": 0.35, "h": 0.8, "label": "Missing inspector", "side": "both"}],
            }
        )
        res = sb.reconcile(sdir, "b1", judge1_json=j1_payload, judge2_json=j2_payload)
        self.assertEqual(res["final_status"], "missing")
        beh = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertEqual(len(beh.get("annotations") or []), 1)
        self.assertEqual(beh["annotations"][0]["label"], "Missing inspector")

    def test_capture_mismatch_requests_recapture(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        mm_payload = json.dumps(
            {
                "behavior_id": "b1",
                "evidence_revision": rev,
                "verdict": "capture_mismatch",
                "note": "app_00.png shows desktop wallpaper.",
            }
        )
        res = sb.reconcile(sdir, "b1", judge1_json=mm_payload, judge2_json=mm_payload)
        self.assertEqual(res["action"], "recapture_required")
        self.assertEqual(res["final_status"], "pending")
        beh = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertEqual(beh["status"], "pending")
        self.assertIsNone(beh["app_observation"])

    def test_reconcile_rejects_prepared_plan_belonging_to_different_session(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_a = sb.paired_session("session_a")
        session_b = sb.paired_session("session_b")
        src_a, app_a = sb.capture_dirs("e1")
        sb.behavior(session_a, "b1", edge_id="e1", frames=[os.path.join(src_a, "e1.png")])
        sb.judged_ready(session_a, "b1", src_a, app_a)

        src_b = sb.png("src_b", "e2.png", color="red")
        app_b = sb.png("app_b", "e2.png", color="white")
        sb.behavior(session_b, "b1", edge_id="e2", frames=[src_b])
        sb.observation(session_b, "b1", frames=[app_b], then_app="Different session panel.")

        coordinator_a = PairedAuditCoordinator(session_a, jobs_root=os.path.join(session_a, "pair_jobs"))
        with self.assertRaises(ValueError):
            coordinator_a.reconcile(
                behaviors_path=sb.behaviors_path(session_b),
                behavior_id="b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in app_00.png.",
            )

        beh_b = read_json(sb.behaviors_path(session_b))["behaviors"][0]
        self.assertEqual(beh_b["status"], "pending")

    def test_reconcile_rejects_stale_plan_after_app_observation_updates(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        updated_app_frame = sb.png("app_updated", "e1.png", color="red")
        sb.observation(sdir, "b1", frames=[updated_app_frame], then_app="Updated observation after prepare.")

        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in app_00.png.",
            )

        beh = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertEqual(beh["status"], "pending")

    def test_record_app_observation_invalidates_existing_implemented_verdict(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in app_00.png.",
            judge2_verdict="implemented",
            judge2_note="Verified in app_00.png.",
        )

        new_frame = sb.png("app_new", "e1.png", color="red")
        sb.observation(sdir, "b1", frames=[new_frame], then_app="Panel disappeared in latest capture.")
        beh = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertEqual(beh["status"], "pending")
        self.assertEqual(beh["judges"], [])
        self.assertNotIn("review_state", beh)

    def test_concurrent_observation_cannot_inherit_prior_reconcile_verdict(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        new_frame = sb.png("app_race", "e1.png", color="red")

        entered_record = threading.Event()
        release_record = threading.Event()
        orig_record_verdict = BehaviorLedger.record_verdict

        def _delayed_record_verdict(ledger_self: BehaviorLedger, **kwargs: object) -> dict[str, object]:
            entered_record.set()
            release_record.wait(timeout=2.0)
            return orig_record_verdict(ledger_self, **kwargs)

        writer_errors: list[BaseException] = []

        def _competing_observer() -> None:
            entered_record.wait(timeout=2.0)
            try:
                sb.observation(sdir, "b1", frames=[new_frame], then_app="Competing observation B.")
            except BaseException as exc:  # pragma: no cover
                writer_errors.append(exc)

        t = threading.Thread(target=_competing_observer)
        t.start()
        try:
            with mock.patch.object(BehaviorLedger, "record_verdict", autospec=True, side_effect=_delayed_record_verdict):
                timer = threading.Timer(0.15, release_record.set)
                timer.start()
                try:
                    sb.reconcile(
                        sdir,
                        "b1",
                        judge1_verdict="implemented",
                        judge1_note="Verified in app_00.png.",
                        judge2_verdict="implemented",
                        judge2_note="Verified in app_00.png.",
                    )
                finally:
                    timer.cancel()
        finally:
            release_record.set()
            t.join(timeout=3.0)

        self.assertEqual(writer_errors, [])
        beh = read_json(sb.behaviors_path(sdir))["behaviors"][0]
        self.assertEqual(beh["app_observation"]["then_app"], "Competing observation B.")
        self.assertEqual(beh["status"], "pending")

    def test_reconcile_rejects_stale_judge_verdict_even_after_reprepare(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan_a = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev_a = (plan_a["jobs"][0].get("evidence_revisions") or {}).get("b1")
        self.assertTrue(rev_a)

        old_j1 = json.dumps({
            "behavior_id": "b1",
            "evidence_revision": rev_a,
            "verdict": "implemented",
            "note": "Verified in app_00.png.",
        })
        old_j2 = json.dumps({
            "behavior_id": "b1",
            "evidence_revision": rev_a,
            "verdict": "implemented",
            "note": "Verified in app_00.png.",
        })

        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="Different behavior observed.")
        plan_b = sb.prepare(sdir, src_caps, app_caps)
        rev_b = (plan_b["jobs"][0].get("evidence_revisions") or {}).get("b1")
        self.assertNotEqual(rev_a, rev_b)

        with self.assertRaisesRegex(ValueError, "evidence_revision"):
            sb.reconcile(sdir, "b1", judge1_json=old_j1, judge2_json=old_j2)

    def test_reconcile_rejects_foreign_session_map_and_allows_idempotent_map_retry(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_a = sb.paired_session("session_a")
        session_b = sb.paired_session("session_b")
        map_a = sb.exploration_map(os.path.join(session_a, "exploration_map.json"))
        map_b = sb.exploration_map(os.path.join(session_b, "exploration_map.json"))
        src_a, app_a = sb.capture_dirs("e0")
        sb.behavior(session_a, "b1", edge_id="e0", frames=[os.path.join(src_a, "e0.png")])
        sb.judged_ready(session_a, "b1", src_a, app_a)

        with self.assertRaisesRegex(ValueError, "map"):
            sb.reconcile(
                session_a,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in app_00.png.",
                map_path=map_b,
            )
        self.assertEqual(read_json(map_b)["edges"][0]["behavior_ids"], [])
        self.assertEqual(read_json(sb.behaviors_path(session_a))["behaviors"][0]["status"], "pending")

        sb.reconcile(
            session_a,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in app_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in app_00.png.",
            map_path=map_a,
        )
        with mock.patch(
            "_autorefine.audit.sync_edge_status_from_behaviors",
            side_effect=OSError("transient map write failure"),
        ):
            with self.assertRaises(OSError):
                sb.reconcile(
                    session_a,
                    "b1",
                    judge1_verdict="implemented",
                    judge1_note="Verified in app_00.png.",
                    judge2_verdict="missing",
                    judge2_note="Missing in app_00.png.",
                    tiebreaker_verdict="implemented",
                    tiebreaker_note="Tiebreaker confirms app_00.png.",
                    map_path=map_a,
                )

        self.assertEqual(read_json(map_a)["edges"][0]["status"], "in_progress")
        retry_res = sb.reconcile(
            session_a,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in app_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in app_00.png.",
            tiebreaker_verdict="implemented",
            tiebreaker_note="Tiebreaker confirms app_00.png.",
            map_path=map_a,
        )
        self.assertEqual(retry_res["final_status"], "implemented")
        self.assertEqual(read_json(map_a)["edges"][0]["status"], "passed")

    def test_reconcile_rejects_missing_evidence_revision_and_invalidates_tiebreaker_on_observation_change(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan_a = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev_a = plan_a["jobs"][0]["evidence_revisions"]["b1"]

        with self.assertRaisesRegex(ValueError, "evidence_revision"):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in app_00.png.",
                evidence_revision=None,
            )

        no_rev_json = json.dumps({"behavior_id": "b1", "verdict": "implemented", "note": "Verified in app_00.png."})
        with self.assertRaisesRegex(ValueError, "evidence_revision"):
            sb.reconcile(sdir, "b1", judge1_json=no_rev_json, judge2_json=no_rev_json, evidence_revision=rev_a)

        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in app_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in app_00.png.",
        )
        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="Rewritten observation text.")
        plan_b = sb.prepare(sdir, src_caps, app_caps)
        rev_b = plan_b["jobs"][0]["evidence_revisions"]["b1"]
        self.assertNotEqual(rev_a, rev_b)

        with self.assertRaisesRegex(ValueError, "not awaiting a tiebreaker"):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="missing",
                judge2_note="Missing in app_00.png.",
                tiebreaker_verdict="implemented",
                tiebreaker_note="Tiebreaker on app_00.png.",
                evidence_revision=rev_b,
            )

    def test_observation_invalidation_downgrades_passed_exploration_edge_to_keep_map_valid(self) -> None:
        from _autorefine.exploration_map import init_exploration_map, upsert_edge, upsert_node, validate_map

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        map_path = os.path.join(sdir, "exploration_map.json")
        init_exploration_map(map_path)
        upsert_node(map_path, node_id="s1", screen="home")
        upsert_edge(map_path, edge_id="e1", kind="launch", from_node="entry", to_node="s1", behavior_ids=["b1"], status="pending")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in app_00.png.",
            judge2_verdict="implemented",
            judge2_note="Verified in app_00.png.",
            map_path=map_path,
        )
        self.assertEqual(read_json(map_path)["edges"][0]["status"], "passed")
        self.assertTrue(validate_map(map_path)["valid"])

        # Recording a changed observation resets b1 -> pending; sibling map edge must downgrade so map stays valid.
        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="Updated observation after fix.")
        self.assertEqual(read_json(map_path)["edges"][0]["status"], "pending")
        diag = validate_map(map_path)
        self.assertTrue(diag["valid"], f"Map invalid after observation change: {diag['errors']}")

    def test_capture_mismatch_retry_succeeds_idempotently_after_transient_map_failure(self) -> None:
        from _autorefine.exploration_map import init_exploration_map, upsert_edge, upsert_node

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        map_path = os.path.join(sdir, "exploration_map.json")
        init_exploration_map(map_path)
        upsert_node(map_path, node_id="s1", screen="home")
        upsert_edge(map_path, edge_id="e1", kind="launch", from_node="entry", to_node="s1", behavior_ids=["b1"], status="pending")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        with mock.patch(
            "_autorefine.audit.sync_edge_status_from_behaviors",
            side_effect=OSError("transient map sync error"),
        ):
            with self.assertRaises(OSError):
                sb.reconcile(
                    sdir,
                    "b1",
                    judge1_verdict="capture_mismatch",
                    judge1_note="Wrong window in app_00.png.",
                    judge2_verdict="capture_mismatch",
                    judge2_note="Wrong window in app_00.png.",
                    map_path=map_path,
                )

        # Retrying the exact same capture_mismatch reconcile must succeed idempotently despite cleared app_observation.
        retried = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="capture_mismatch",
            judge1_note="Wrong window in app_00.png.",
            judge2_verdict="capture_mismatch",
            judge2_note="Wrong window in app_00.png.",
            map_path=map_path,
        )
        self.assertEqual(retried["action"], "recapture_required")
        self.assertEqual(retried["final_status"], "pending")

    def test_reconcile_freezes_primary_verdicts_blocks_overwrite_and_clears_review_on_manual_override(self) -> None:
        from _autorefine.ledgers import record_behavior_verdict

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        # 1. Split freezes primary verdicts; submitting different primary verdicts without tiebreaker must fail.
        split_res = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in app_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in app_00.png.",
        )
        self.assertEqual(split_res["action"], "rejudge_once")
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="implemented",
                judge2_note="Changed mind on app_00.png.",
            )

        # 2. Finalize on fresh session, then reject overwriting unanimous decision on same revision.
        sdir2 = sb.paired_session("session2")
        sb.behavior(sdir2, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir2, "b1", src_caps, app_caps)
        sb.reconcile(
            sdir2,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in app_00.png.",
            judge2_verdict="implemented",
            judge2_note="Verified in app_00.png.",
        )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir2,
                "b1",
                judge1_verdict="missing",
                judge1_note="Contradictory app_00.png.",
                judge2_verdict="missing",
                judge2_note="Contradictory app_00.png.",
            )

        # 3. Direct manual override to missing invalidates prior review metadata so replaying old votes is rejected.
        record_behavior_verdict(
            os.path.join(sdir2, "behaviors.json"),
            behavior_id="b1",
            status="missing",
            verdict_note="Manual regression override.",
        )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir2,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in app_00.png.",
            )

    def test_evidence_revision_changes_on_instruction_update_and_preserves_prior_attempt_bundle(self) -> None:
        from _autorefine.session import init_or_update_brief

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", instructions=["Initial instruction."])
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan_1 = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev_1 = plan_1["jobs"][0]["evidence_revisions"]["b1"]
        j1_prompt_1 = plan_1["jobs"][0]["judge_1_prompt"]
        self.assertTrue(os.path.isfile(j1_prompt_1))

        # Updating user instructions must change evidence_revision AND keep the earlier attempt bundle immutable.
        init_or_update_brief(
            os.path.join(sdir, "brief.json"),
            instructions=["New strict visual rule."],
        )
        plan_2 = sb.prepare(sdir, src_caps, app_caps)
        rev_2 = plan_2["jobs"][0]["evidence_revisions"]["b1"]
        j1_prompt_2 = plan_2["jobs"][0]["judge_1_prompt"]
        self.assertNotEqual(rev_1, rev_2, "Updating user instructions must change evidence_revision")
        self.assertNotEqual(j1_prompt_1, j1_prompt_2, "New attempt must stage into a distinct immutable directory")
        self.assertTrue(os.path.isfile(j1_prompt_1), "Prior attempt's prompt must remain intact for in-flight judges")

    def test_structured_verdict_parsing_rejects_enclosing_fallback_duplicates_and_missing_explicit_map(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        # Enclosing evidence_revision without item-level evidence_revision must be rejected.
        enclosing_only = json.dumps(
            {
                "evidence_revision": rev,
                "verdicts": [{"behavior_id": "b1", "verdict": "implemented", "note": "Verified in app_00.png."}],
            }
        )
        with self.assertRaisesRegex(ValueError, "evidence_revision"):
            sb.reconcile(sdir, "b1", judge1_json=enclosing_only, judge2_json=enclosing_only, evidence_revision=None)

        # Duplicate behavior_id entries in verdicts[] must be rejected.
        dup_verdicts = json.dumps(
            {
                "verdicts": [
                    {"behavior_id": "b1", "evidence_revision": rev, "verdict": "implemented", "note": "app_00.png"},
                    {"behavior_id": "b1", "evidence_revision": rev, "verdict": "missing", "note": "app_00.png"},
                ]
            }
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            sb.reconcile(sdir, "b1", judge1_json=dup_verdicts, judge2_json=dup_verdicts, evidence_revision=None)

        # Explicit nonexistent map inside session dir must fail before mutating behaviors.json.
        missing_map = os.path.join(sdir, "does_not_exist_map.json")
        with self.assertRaises((FileNotFoundError, ValueError)):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in app_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in app_00.png.",
                map_path=missing_map,
            )
        self.assertEqual(read_json(os.path.join(sdir, "behaviors.json"))["behaviors"][0]["status"], "pending")
