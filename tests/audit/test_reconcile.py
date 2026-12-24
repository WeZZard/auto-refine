"""Unit tests for fail-closed two-judge reconciliation, tiebreakers, and annotations."""

from __future__ import annotations

import json
import os
import threading
import unittest
from unittest import mock

from _autorefine.audit.paired_audit import PairedAuditCoordinator
from _autorefine.ledger.ledgers import BehaviorLedger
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
            "_autorefine.audit.paired_audit.sync_edge_status_from_behaviors",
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
