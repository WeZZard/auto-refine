"""Unit tests for fail-closed two-judge reconciliation, tiebreakers, and annotations."""

from __future__ import annotations

import json
import os
import threading
import unittest
from unittest import mock

from _autorefine.audit import PairedAuditCoordinator
from _autorefine.exploration_map import ExplorationMap
from _autorefine.primitives import load_json
from _autorefine.session import evaluate_state, record_round_state
from _autorefine.slicer import RunManifestStore
from tests.support.builders import SessionBuilder, controller_args
from tests.support.files import make_temp_dir, read_json, read_text, write_json, write_text


def _first_beh(map_path: str) -> dict[str, object]:
    return ExplorationMap.iter_behaviors(read_json(map_path))[0]


class ReconcileTests(unittest.TestCase):
    def test_legacy_plan_can_finish_a_split_but_cannot_vote_on_an_assigned_review(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        session = sb.paired_session()
        src, app = sb.capture_dirs()
        graph = ExplorationMap(sb.ensure_edge(session))
        sb.behavior(session, "panel", frames=[os.path.join(src, "e1.png")])
        sb.observation(session, "panel", frames=[os.path.join(app, "e1.png")])
        behavior = _first_beh(graph.path)
        jobs = os.path.join(session, "pair_jobs")
        token = "a" * 64
        revision = PairedAuditCoordinator.compute_evidence_revision(graph.path, behavior, token)
        # Unversioned plans stored the complete job on each behavior.
        write_json(os.path.join(jobs, "internal_plan.json"), {
            "session_dir": session, "map_path": graph.path, "jobs_root": jobs,
            "behaviors": {"panel": {
                "job_id": "pair_001_e1", "edge_id": "e1", "phase": "ready_for_judges",
                "attempt_token": token, "evidence_revision": revision,
                "source_captures_dir": src, "app_captures_dir": app,
                "staged_source_hashes": behavior["source_evidence"]["frame_sha256s"],
                "staged_app_hashes": behavior["app_observation"]["frame_sha256s"],
                "tiebreaker_prompt_body": "Inspect the recorded frames.",
            }},
        })
        votes = dict(judge1_verdict="PASS", judge1_note="Visible in app_00.",
                     judge2_verdict="differs", judge2_note="Different from source_00.",
                     evidence_revision=revision)
        self.assertEqual(sb.reconcile(session, "panel", **votes)["action"], "rejudge_once")
        votes.update(tiebreaker_verdict="matches", tiebreaker_note="Equivalent in app_00 and source_00.")
        self.assertEqual(sb.reconcile(session, "panel", **votes)["final_status"], "implemented")
        self.assertEqual(graph.summarize()["quality"]["total"], 0)
        graph.set_review(edge_id="e1", goal="sync", given="A device is visible.",
                         when="Select the device.", expectation="Show its name.")
        with self.assertRaisesRegex(ValueError, "legacy vote"):
            sb.reconcile(session, "panel", **votes)
        self.assertFalse(graph.summarize()["behaviors"]["all_implemented"])

    def test_only_rerecording_the_prepared_native_case_invalidates_its_verdict(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session()
        sb.behavior(sdir, "panel", frames=[sb.png("src", "e1.png")])
        frame = sb.png("run-1", "slices", "panel-open", "visual", "frame_00000.png", color="blue")
        meta = write_json(sb.path("run-1", "cases", "panel-open", "recording_meta.json"), {"target_fps": 30})
        sb.observation(sdir, "panel", frames=[frame])
        store = RunManifestStore(sb.path("run-1"))

        def record_panel() -> None:
            store.record_case({"case_id": "panel-open", "raw_case_id": "e1", "exit_code": 0})
            store.record_integrity_check("panel-open", check_key="inputs_check_passed")

        record_panel()
        replace_on_next_read = False
        load = RunManifestStore.load

        def read_recording_metadata(path: str) -> dict:
            nonlocal replace_on_next_read
            data = load_json(path)
            if path == meta:
                replace_on_next_read = True
            return data

        def load_then_rerecord(run: RunManifestStore, **kwargs) -> dict:
            nonlocal replace_on_next_read
            snapshot = load(run, **kwargs)
            if replace_on_next_read and run.path == store.path:
                # A second verified recording has identical frame bytes. The plan must
                # retain the generation of the case it just verified.
                replace_on_next_read = False
                record_panel()
            return snapshot

        with (
            mock.patch("_autorefine.audit.load_json", side_effect=read_recording_metadata),
            mock.patch.object(RunManifestStore, "load", load_then_rerecord),
        ):
            sb.prepare(sdir, sb.path("src"), store.run_dir)
        self.assertEqual(store.get_case_state("panel-open"), (True, 2))
        votes = dict(
            judge1_verdict="implemented", judge1_note="Verified destination_00.",
            judge2_verdict="implemented", judge2_note="Verified destination_00.",
        )
        with self.assertRaisesRegex(ValueError, "capture generation changed"):
            sb.reconcile(sdir, "panel", **votes)
        self.assertEqual(_first_beh(sb.map_path(sdir))["status"], "pending")

        def rerecord_during_live_check(path: str) -> dict:
            data = load_json(path)
            if path == meta:
                record_panel()
            return data

        sb.prepare(sdir, sb.path("src"), store.run_dir)
        with (
            mock.patch("_autorefine.audit.load_json", side_effect=rerecord_during_live_check),
            self.assertRaisesRegex(ValueError, r"(?i)(capture|recording).*changed"),
        ):
            sb.reconcile(sdir, "panel", **votes)
        self.assertEqual(_first_beh(sb.map_path(sdir))["status"], "pending")

        sb.prepare(sdir, sb.path("src"), store.run_dir)
        store.record_case({"case_id": "other"})
        sb.reconcile(sdir, "panel", **votes)
        self.assertEqual(_first_beh(sb.map_path(sdir))["status"], "implemented")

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
                judge1_note="destination_00",
                judge2_verdict="implemented",
                judge2_note="destination_00",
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

        beh = _first_beh(sb.map_path(sdir))
        self.assertEqual(beh["status"], "pending")

    def test_shared_edge_waits_for_all_observations_then_reconciles_each_behavior_independently(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session()
        src, app = sb.capture_dirs()
        frame = os.path.join(src, "e1.png")
        sb.behavior(sdir, "panel", frames=[frame])
        sb.behavior(
            sdir, "focus", frames=[frame], title="Search gains focus", then_source="The search field gains focus."
        )

        sb.observation(sdir, "panel", frames=[os.path.join(app, "e1.png")])
        (waiting,) = sb.prepare(sdir, src, app)["jobs"]
        self.assertEqual(waiting["phase"], "awaiting_app_observation")
        self.assertEqual(waiting["observer_trigger_map"], {"obs_01": "panel", "obs_02": "focus"})
        self.assertIsNone(waiting["judge_1_prompt"])

        sb.observation(sdir, "focus", frames=waiting["app_frames"], then_app="The search field stays unfocused.")
        (job,) = sb.prepare(sdir, src, app)["jobs"]
        revisions = job["evidence_revisions"]
        self.assertNotEqual(revisions["panel"], revisions["focus"])
        votes = [
            {"behavior_id": "panel", "evidence_revision": revisions["panel"],
             "verdict": "implemented", "note": "The panel opens in destination_00."},
            {"behavior_id": "focus", "evidence_revision": revisions["focus"],
             "verdict": "missing", "note": "The field lacks focus in destination_00."},
        ]
        for behavior_id in ("focus", "panel"):
            sb.reconcile(
                sdir, behavior_id,
                judge1_json=json.dumps({"verdicts": votes}), judge2_json=json.dumps({"verdicts": votes[::-1]}),
            )

        behaviors = ExplorationMap.iter_behaviors(read_json(sb.map_path(sdir)))
        statuses = {b["behavior_id"]: b["status"] for b in behaviors}
        self.assertEqual(statuses, {"panel": "implemented", "focus": "missing"})

    def test_reconcile_checks_prepared_source_frames_after_original_edge_is_removed(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session()
        src, app = sb.capture_dirs("e2")
        sb.png("app", "e1.png", color="blue")
        frame = sb.png("session", "source", "settled.png")
        sb.behavior(sdir, "panel", frames=[frame])
        emap = ExplorationMap(sb.map_path(sdir))
        emap.record_edge_capture(edge_id="e1", slot="source_capture", capture={"frames": ["source/settled.png"]})
        sb.judged_ready(sdir, "panel", src, app)

        sb.behavior(sdir, "panel", edge_id="e2", frames=[os.path.join(src, "e2.png")])
        sb.observation(sdir, "panel", frames=[os.path.join(app, "e2.png")])
        emap.delete_edge("e1", prune_orphan_nodes=True)
        sb.png("session", "source", "settled.png", color="red")
        with self.assertRaisesRegex(ValueError, "live source capture .* changed"):
            sb.reconcile(
                sdir, "panel",
                judge1_verdict="implemented", judge1_note="Verified destination_00.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.",
            )
        self.assertEqual(_first_beh(sb.map_path(sdir))["status"], "pending")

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
            judge1_note="Matches source_00 and destination_00.",
            judge2_verdict="implemented",
            judge2_note="Confirmed in destination_00.",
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
            judge1_note="Looks ok in destination_00.",
            judge2_verdict="missing",
            judge2_note="Missing in destination_00.",
        )
        self.assertEqual(split["action"], "rejudge_once")
        self.assertEqual(split["final_status"], "under_review")
        self.assertTrue(os.path.isfile(split["tiebreaker_prompt"]))

        b_state = _first_beh(sb.map_path(sdir))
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
            judge1_note="Looks ok in destination_00.",
            judge2_verdict="missing",
            judge2_note="Missing in destination_00.",
        )
        tb = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Looks ok in destination_00.",
            judge2_verdict="missing",
            judge2_note="Missing in destination_00.",
            tiebreaker_verdict="inconclusive",
            tiebreaker_note="Ambiguous in destination_00.",
        )
        self.assertEqual(tb["action"], "recorded_after_tiebreaker")
        self.assertEqual(tb["final_status"], "unresolved")
        beh = _first_beh(sb.map_path(sdir))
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
            judge1_note="destination_00",
            judge2_verdict="missing",
            judge2_note="destination_00",
        )
        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="destination_00",
            judge2_verdict="missing",
            judge2_note="destination_00",
            tiebreaker_verdict="inconclusive",
            tiebreaker_note="destination_00",
        )

        with self.assertRaisesRegex(ValueError, "not awaiting a tiebreaker"):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="destination_00",
                judge2_verdict="missing",
                judge2_note="destination_00",
                tiebreaker_verdict="implemented",
                tiebreaker_note="destination_00",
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
                "note": "Panel absent in destination_00.png compared with source_00.png.",
                "annotations": [{"x": 0.6, "y": 0.1, "w": 0.35, "h": 0.8, "label": "Missing inspector", "side": "both"}],
            }
        )
        j2_payload = json.dumps(
            {
                "behavior_id": "b1",
                "evidence_revision": rev,
                "verdict": "missing",
                "note": "No inspector rendered in destination_00.png.",
                "annotations": [{"x": 0.6, "y": 0.1, "w": 0.35, "h": 0.8, "label": "Missing inspector", "side": "both"}],
            }
        )
        res = sb.reconcile(sdir, "b1", judge1_json=j1_payload, judge2_json=j2_payload)
        self.assertEqual(res["final_status"], "missing")
        beh = _first_beh(sb.map_path(sdir))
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
                "note": "destination_00.png shows desktop wallpaper.",
            }
        )
        res = sb.reconcile(sdir, "b1", judge1_json=mm_payload, judge2_json=mm_payload)
        self.assertEqual(res["action"], "recapture_required")
        self.assertEqual(res["final_status"], "pending")
        beh = _first_beh(sb.map_path(sdir))
        self.assertEqual(beh["status"], "pending")
        self.assertIsNone(beh["app_observation"])

    def test_tiebreaker_capture_mismatch_retains_all_votes_and_requires_a_new_observation(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        sdir = sb.paired_session()
        src_caps, app_caps = sb.capture_dirs()
        sb.behavior(sdir, "b1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        primary = {
            "judge1_verdict": "implemented", "judge1_note": "Panel appears in destination_00.",
            "judge2_verdict": "missing", "judge2_note": "Panel missing in destination_00.",
        }
        sb.reconcile(sdir, "b1", **primary)
        result = sb.reconcile(
            sdir, "b1", **primary, tiebreaker_verdict="capture_mismatch",
            tiebreaker_note="The wrong window was captured in destination_00.",
        )
        self.assertEqual(result["action"], "recapture_required")
        self.assertFalse(result["agreed"])
        self.assertEqual([j["verdict"] for j in result["judges"]], ["implemented", "missing", "capture_mismatch"])
        behavior = _first_beh(sb.map_path(sdir))
        self.assertEqual(behavior["status"], "pending")
        self.assertIsNone(behavior["app_observation"])
        self.assertEqual(behavior["annotations"], [])
        self.assertEqual(behavior["review_state"]["state"], "recapture_required")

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
                map_path=sb.map_path(session_b),
                behavior_id="b1",
                judge1_verdict="implemented",
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in destination_00.png.",
            )

        beh_b = _first_beh(sb.map_path(session_b))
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
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in destination_00.png.",
            )

        beh = _first_beh(sb.map_path(sdir))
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
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="implemented",
            judge2_note="Verified in destination_00.png.",
        )

        new_frame = sb.png("app_new", "e1.png", color="red")
        sb.observation(sdir, "b1", frames=[new_frame], then_app="Panel disappeared in latest capture.")
        beh = _first_beh(sb.map_path(sdir))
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
        orig_record_verdict = ExplorationMap.record_verdict

        def _delayed_record_verdict(map_self: ExplorationMap, **kwargs: object) -> dict[str, object]:
            entered_record.set()
            release_record.wait(timeout=2.0)
            return orig_record_verdict(map_self, **kwargs)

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
            with mock.patch.object(ExplorationMap, "record_verdict", autospec=True, side_effect=_delayed_record_verdict):
                timer = threading.Timer(0.15, release_record.set)
                timer.start()
                try:
                    sb.reconcile(
                        sdir,
                        "b1",
                        judge1_verdict="implemented",
                        judge1_note="Verified in destination_00.png.",
                        judge2_verdict="implemented",
                        judge2_note="Verified in destination_00.png.",
                    )
                finally:
                    timer.cancel()
        finally:
            release_record.set()
            t.join(timeout=3.0)

        self.assertEqual(writer_errors, [])
        beh = _first_beh(sb.map_path(sdir))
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
            "note": "Verified in destination_00.png.",
        })
        old_j2 = json.dumps({
            "behavior_id": "b1",
            "evidence_revision": rev_a,
            "verdict": "implemented",
            "note": "Verified in destination_00.png.",
        })

        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="Different behavior observed.")
        plan_b = sb.prepare(sdir, src_caps, app_caps)
        rev_b = (plan_b["jobs"][0].get("evidence_revisions") or {}).get("b1")
        self.assertNotEqual(rev_a, rev_b)

        with self.assertRaisesRegex(ValueError, "evidence_revision"):
            sb.reconcile(sdir, "b1", judge1_json=old_j1, judge2_json=old_j2)

    def test_reconcile_rejects_foreign_session_map_and_allows_idempotent_map_retry(self) -> None:
        from _autorefine import exploration_map as map_mod

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_a = sb.paired_session("session_a")
        session_b = sb.paired_session("session_b")
        map_a = sb.exploration_map(os.path.join(session_a, "exploration_map.json"))
        map_b = sb.exploration_map(os.path.join(session_b, "exploration_map.json"))
        src_a, app_a = sb.capture_dirs("e0")
        sb.behavior(session_a, "b1", edge_id="e0", frames=[os.path.join(src_a, "e0.png")])
        sb.judged_ready(session_a, "b1", src_a, app_a)
        sb.pass_quality(session_a, "e0")

        with self.assertRaisesRegex(ValueError, "map"):
            sb.reconcile(
                session_a,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in destination_00.png.",
                map_path=map_b,
            )
        self.assertEqual(read_json(map_b)["edges"][0]["behaviors"], [])
        self.assertEqual(_first_beh(map_a)["status"], "pending")

        sb.reconcile(
            session_a,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in destination_00.png.",
            map_path=map_a,
        )
        with mock.patch.object(map_mod, "save_json", side_effect=OSError("transient map write failure")):
            with self.assertRaises(OSError):
                sb.reconcile(
                    session_a,
                    "b1",
                    judge1_verdict="implemented",
                    judge1_note="Verified in destination_00.png.",
                    judge2_verdict="missing",
                    judge2_note="Missing in destination_00.png.",
                    tiebreaker_verdict="implemented",
                    tiebreaker_note="Tiebreaker confirms destination_00.png.",
                    map_path=map_a,
                )

        self.assertEqual(read_json(map_a)["edges"][0]["status"], "in_progress")
        retry_res = sb.reconcile(
            session_a,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in destination_00.png.",
            tiebreaker_verdict="implemented",
            tiebreaker_note="Tiebreaker confirms destination_00.png.",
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
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in destination_00.png.",
                evidence_revision=None,
            )

        no_rev_json = json.dumps({"behavior_id": "b1", "verdict": "implemented", "note": "Verified in destination_00.png."})
        with self.assertRaisesRegex(ValueError, "evidence_revision"):
            sb.reconcile(sdir, "b1", judge1_json=no_rev_json, judge2_json=no_rev_json, evidence_revision=rev_a)

        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in destination_00.png.",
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
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="missing",
                judge2_note="Missing in destination_00.png.",
                tiebreaker_verdict="implemented",
                tiebreaker_note="Tiebreaker on destination_00.png.",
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
        upsert_edge(map_path, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        sb.pass_quality(sdir)
        sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="implemented",
            judge2_note="Verified in destination_00.png.",
            map_path=map_path,
        )
        self.assertEqual(read_json(map_path)["edges"][0]["status"], "passed")
        self.assertTrue(validate_map(map_path)["valid"])

        # Recording a changed observation resets b1 -> pending; owning map edge must downgrade so map stays valid.
        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="Updated observation after fix.")
        self.assertEqual(read_json(map_path)["edges"][0]["status"], "pending")
        diag = validate_map(map_path)
        self.assertTrue(diag["valid"], f"Map invalid after observation change: {diag['errors']}")

    def test_capture_mismatch_retry_succeeds_idempotently_after_transient_map_failure(self) -> None:
        from _autorefine import exploration_map as map_mod
        from _autorefine.exploration_map import init_exploration_map, upsert_edge, upsert_node

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        map_path = os.path.join(sdir, "exploration_map.json")
        init_exploration_map(map_path)
        upsert_node(map_path, node_id="s1", screen="home")
        upsert_edge(map_path, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)

        with mock.patch.object(map_mod, "save_json", side_effect=OSError("transient map write error")):
            with self.assertRaises(OSError):
                sb.reconcile(
                    sdir,
                    "b1",
                    judge1_verdict="capture_mismatch",
                    judge1_note="Wrong window in destination_00.png.",
                    judge2_verdict="capture_mismatch",
                    judge2_note="Wrong window in destination_00.png.",
                    map_path=map_path,
                )

        # Retrying the exact same capture_mismatch reconcile must succeed, and a second replay is also idempotent.
        retried = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="capture_mismatch",
            judge1_note="Wrong window in destination_00.png.",
            judge2_verdict="capture_mismatch",
            judge2_note="Wrong window in destination_00.png.",
            map_path=map_path,
        )
        self.assertEqual(retried["action"], "recapture_required")
        self.assertEqual(retried["final_status"], "pending")
        replayed = sb.reconcile(
            sdir,
            "b1",
            judge1_verdict="capture_mismatch",
            judge1_note="Wrong window in destination_00.png.",
            judge2_verdict="capture_mismatch",
            judge2_note="Wrong window in destination_00.png.",
            map_path=map_path,
        )
        self.assertEqual(replayed["action"], "recapture_required")
        self.assertEqual(replayed["final_status"], "pending")

    def test_reconcile_freezes_primary_verdicts_blocks_overwrite_and_clears_review_on_manual_override(self) -> None:
        from _autorefine.exploration_map import record_behavior_verdict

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
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="missing",
            judge2_note="Missing in destination_00.png.",
        )
        self.assertEqual(split_res["action"], "rejudge_once")
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Changed mind on destination_00.png.",
            )

        # 2. Finalize on fresh session, then reject overwriting unanimous decision on same revision.
        sdir2 = sb.paired_session("session2")
        sb.behavior(sdir2, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir2, "b1", src_caps, app_caps)
        sb.reconcile(
            sdir2,
            "b1",
            judge1_verdict="implemented",
            judge1_note="Verified in destination_00.png.",
            judge2_verdict="implemented",
            judge2_note="Verified in destination_00.png.",
        )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir2,
                "b1",
                judge1_verdict="missing",
                judge1_note="Contradictory destination_00.png.",
                judge2_verdict="missing",
                judge2_note="Contradictory destination_00.png.",
            )

        # 3. Direct manual override to missing invalidates prior review metadata so replaying old votes is rejected.
        record_behavior_verdict(
            sb.map_path(sdir2),
            behavior_id="b1",
            status="missing",
            verdict_note="Manual regression override.",
        )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir2,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in destination_00.png.",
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
                "verdicts": [{"behavior_id": "b1", "verdict": "implemented", "note": "Verified in destination_00.png."}],
            }
        )
        with self.assertRaisesRegex(ValueError, "evidence_revision"):
            sb.reconcile(sdir, "b1", judge1_json=enclosing_only, judge2_json=enclosing_only, evidence_revision=None)

        # Duplicate behavior_id entries in verdicts[] must be rejected.
        dup_verdicts = json.dumps(
            {
                "verdicts": [
                    {"behavior_id": "b1", "evidence_revision": rev, "verdict": "implemented", "note": "destination_00.png"},
                    {"behavior_id": "b1", "evidence_revision": rev, "verdict": "missing", "note": "destination_00.png"},
                ]
            }
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            sb.reconcile(sdir, "b1", judge1_json=dup_verdicts, judge2_json=dup_verdicts, evidence_revision=None)

        # Explicit nonexistent map inside session dir must fail before mutating exploration_map.json.
        missing_map = os.path.join(sdir, "does_not_exist_map.json")
        with self.assertRaises((FileNotFoundError, ValueError)):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in destination_00.png.",
                map_path=missing_map,
            )
        self.assertEqual(_first_beh(sb.map_path(sdir))["status"], "pending")

    def test_judge_bundle_is_immutable_across_observation_change_and_reconcile_rejects_live_brief_edits(self) -> None:
        from _autorefine.session import init_or_update_brief

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", instructions=["Rule one."])
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan_1 = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev_1 = plan_1["jobs"][0]["evidence_revisions"]["b1"]
        j1_path_1 = plan_1["jobs"][0]["judge_1_prompt"]
        orig_prompt_text = read_text(j1_path_1)

        # H-04: Changing only app_observation text must create a distinct immutable bundle (never overwrite j1_path_1).
        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="Different blind observation.")
        plan_2 = sb.prepare(sdir, src_caps, app_caps)
        j1_path_2 = plan_2["jobs"][0]["judge_1_prompt"]
        self.assertNotEqual(j1_path_1, j1_path_2, "Changed app observation reused and overwrote prior judge directory")
        self.assertEqual(read_text(j1_path_1), orig_prompt_text)

        # H-05: Appending a user instruction to brief.json must invalidate reconcile IMMEDIATELY without re-prepare.
        rev_2 = plan_2["jobs"][0]["evidence_revisions"]["b1"]
        init_or_update_brief(os.path.join(sdir, "brief.json"), instructions=["Rule two added after prepare."])
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir,
                "b1",
                judge1_verdict="implemented",
                judge1_note="Verified in destination_00.png.",
                judge2_verdict="implemented",
                judge2_note="Verified in destination_00.png.",
                evidence_revision=rev_2,
            )

    def test_cross_store_map_invalidation_recovers_on_retry_and_invalid_explicit_map_is_rejected(self) -> None:
        from _autorefine import exploration_map as map_mod
        from _autorefine.exploration_map import init_exploration_map, upsert_edge, upsert_node

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        map_path = os.path.join(sdir, "exploration_map.json")
        init_exploration_map(map_path)
        upsert_node(map_path, node_id="s1", screen="home")
        upsert_edge(map_path, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir, "b1", src_caps, app_caps)
        sb.pass_quality(sdir)
        sb.reconcile(
            sdir, "b1",
            judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
            judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
            map_path=map_path,
        )
        self.assertEqual(read_json(map_path)["edges"][0]["status"], "passed")

        # Single-file atomic save failure leaves previous state untouched; retrying atomically updates observation and edge.
        real_save = map_mod.save_json
        failed_map = {"done": False}

        def _fail_first_map_save(path: str, payload: object) -> None:
            if not failed_map["done"] and os.path.basename(path) == "exploration_map.json":
                failed_map["done"] = True
                raise OSError("simulated map save failure")
            real_save(path, payload)

        with mock.patch.object(map_mod, "save_json", side_effect=_fail_first_map_save):
            with self.assertRaises(OSError):
                sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="New observation.")
        self.assertTrue(failed_map["done"])
        self.assertEqual(read_json(map_path)["edges"][0]["status"], "passed")

        sb.observation(sdir, "b1", frames=[os.path.join(app_caps, "e1.png")], then_app="New observation.")
        self.assertEqual(read_json(map_path)["edges"][0]["status"], "pending")

        # M-01: Structurally invalid map (has edge e1 with behavior b1 but references missing_node) must be rejected before mutation.
        sdir_bad = sb.paired_session("session_bad_map")
        sb.behavior(sdir_bad, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir_bad, "b1", src_caps, app_caps)
        bad_map = os.path.join(sdir_bad, "exploration_map.json")
        orig_beh = read_json(bad_map)["edges"][-1]["behaviors"][0]
        with open(bad_map, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "schema_version": 3,
                    "entry_node_id": "entry",
                    "nodes": [{"id": "entry", "kind": "entry"}],
                    "edges": [{"id": "e1", "kind": "launch", "from": "entry", "to": "missing_node", "status": "pending", "behaviors": [orig_beh]}],
                },
                fh,
            )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir_bad, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                map_path=bad_map,
            )
        self.assertEqual(_first_beh(bad_map)["status"], "pending")

    def test_pre_vote_manual_override_invalidates_plan_and_tiebreaker_rejects_rewritten_primary_notes(self) -> None:
        from _autorefine.exploration_map import record_behavior_verdict

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session_pre_override")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        plan = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        # H-07: Manual override BEFORE any judge votes arrive must invalidate the outstanding prepared plan.
        record_behavior_verdict(
            sb.map_path(sdir),
            behavior_id="b1",
            status="missing",
            verdict_note="Human marked missing before judges returned.",
        )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir, "b1",
                judge1_verdict="implemented", judge1_note="Late judge 1 destination_00.png.",
                judge2_verdict="implemented", judge2_note="Late judge 2 destination_00.png.",
                evidence_revision=rev,
            )

        # M-03: Tiebreaker submission must reject altered primary judge notes/annotations.
        sdir_tb = sb.paired_session("session_tb_freeze")
        sb.behavior(sdir_tb, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])
        sb.judged_ready(sdir_tb, "b1", src_caps, app_caps)
        sb.reconcile(
            sdir_tb, "b1",
            judge1_verdict="implemented", judge1_note="Original note one destination_00.png.",
            judge2_verdict="missing", judge2_note="Original note two destination_00.png.",
        )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir_tb, "b1",
                judge1_verdict="implemented", judge1_note="REWRITTEN primary note destination_00.png.",
                judge2_verdict="missing", judge2_note="Original note two destination_00.png.",
                tiebreaker_verdict="implemented", tiebreaker_note="Tiebreaker destination_00.png.",
            )

    def test_audit_verifies_staged_bundle_binds_timing_labels_live_captures_behavior_moves_manual_overrides_and_map_lock(self) -> None:
        from _autorefine import exploration_map as map_mod
        from _autorefine.exploration_map import (
            delete_edge, init_exploration_map, record_behavior_verdict, upsert_behavior, upsert_edge, upsert_node,
            validate_map,
        )
        from _autorefine.session import init_or_update_brief

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)

        # 1. H-04: truncated staged prompt is repaired on re-prepare, and changing frame timing label changes evidence_revision.
        sdir = sb.paired_session("s_bundle", instructions=["Rule 1."])
        src_dir = os.path.join(tmp, "timed_src")
        app_dir = os.path.join(tmp, "timed_app")
        os.makedirs(os.path.join(src_dir, "e1"), exist_ok=True)
        os.makedirs(os.path.join(app_dir, "e1"), exist_ok=True)
        src_img = sb.png("timed_src", "e1", "t_0ms.png", color="green")
        app_img = sb.png("timed_app", "e1", "t_0ms.png", color="green")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[src_img])
        sb.observation(sdir, "b1", frames=[app_img], then_app="Opens cleanly.")
        plan_1 = sb.prepare(sdir, src_dir, app_dir)
        rev_1 = plan_1["jobs"][0]["evidence_revisions"]["b1"]
        j1_path = plan_1["jobs"][0]["judge_1_prompt"]
        write_text(j1_path, "TRUNCATED")
        sb.prepare(sdir, src_dir, app_dir)
        self.assertNotEqual(read_text(j1_path), "TRUNCATED", "Re-prepare trusted truncated judge prompt without verification")

        # Rename frame timing label t_0ms.png -> t_500ms.png (identical bytes!) -> evidence_revision MUST change.
        renamed_app = os.path.join(app_dir, "e1", "t_500ms.png")
        os.replace(app_img, renamed_app)
        sb.prepare(sdir, src_dir, app_dir)
        sb.observation(sdir, "b1", frames=[renamed_app], then_app="Opens cleanly.")
        plan_500 = sb.prepare(sdir, src_dir, app_dir)
        rev_500 = plan_500["jobs"][0]["evidence_revisions"]["b1"]
        self.assertNotEqual(rev_1, rev_500, "Changing frame timing label did not change evidence_revision")

        # 2. H-05: mutating live app capture bytes without re-prepare must reject reconcile,
        #    and replay after brief edit must reject reconcile.
        sb.png("timed_app", "e1", "t_500ms.png", color="red")
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_500,
            )

        sdir_rep = sb.paired_session("s_replay_brief", instructions=["Initial."])
        map_rep = os.path.join(sdir_rep, "exploration_map.json")
        init_exploration_map(map_rep)
        upsert_node(map_rep, node_id="s1", screen="home")
        upsert_edge(map_rep, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        src_r, app_r = sb.capture_dirs("e1")
        sb.behavior(sdir_rep, "b1", edge_id="e1", frames=[os.path.join(src_r, "e1.png")])
        plan_r = sb.judged_ready(sdir_rep, "b1", src_r, app_r)
        rev_r = plan_r["jobs"][0]["evidence_revisions"]["b1"]
        sb.reconcile(
            sdir_rep, "b1",
            judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
            judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
            evidence_revision=rev_r,
        )
        init_or_update_brief(os.path.join(sdir_rep, "brief.json"), instructions=["New strict rule after commit."])
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir_rep, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_r,
                map_path=map_rep,
            )

        # 3. H-06: moving an implemented behavior from passed edge e1 -> e2 downgrades e1 and keeps map valid.
        sdir_mv = sb.paired_session("s_move")
        map_mv = os.path.join(sdir_mv, "exploration_map.json")
        init_exploration_map(map_mv)
        upsert_node(map_mv, node_id="s1", screen="home")
        upsert_node(map_mv, node_id="s2", screen="detail")
        upsert_edge(map_mv, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        upsert_edge(map_mv, edge_id="e2", kind="ui_action", from_node="s1", to_node="s2", action="Open", status="pending")
        sb.behavior(sdir_mv, "b1", edge_id="e1", frames=[os.path.join(src_r, "e1.png")])
        sb.judged_ready(sdir_mv, "b1", src_r, app_r)
        sb.pass_quality(sdir_mv)
        sb.reconcile(
            sdir_mv, "b1",
            judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
            judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
            map_path=map_mv,
        )
        self.assertEqual(read_json(map_mv)["edges"][0]["status"], "passed")
        real_save = map_mod.save_json
        fail_mv = {"done": False}

        def _fail_first_move_map(path: str, payload: object) -> None:
            if not fail_mv["done"] and os.path.basename(path) == "exploration_map.json":
                fail_mv["done"] = True
                raise OSError("transient map fail on move")
            real_save(path, payload)

        with mock.patch.object(map_mod, "save_json", side_effect=_fail_first_move_map):
            with self.assertRaises(OSError):
                upsert_behavior(
                    map_mv,
                    behavior_id="b1", edge_id="e2", title="Moved", given="On home", when="Tap",
                    then_source="Opens detail.", source_frames=[os.path.join(src_r, "e1.png")],
                )
        upsert_behavior(
            map_mv,
            behavior_id="b1", edge_id="e2", title="Moved", given="On home", when="Tap",
            then_source="Opens detail.", source_frames=[os.path.join(src_r, "e1.png")],
        )
        self.assertTrue(validate_map(map_mv)["valid"], f"Map invalid after retried move: {validate_map(map_mv)['errors']}")
        self.assertEqual(read_json(map_mv)["edges"][0]["status"], "pending")
        self.assertEqual(read_json(map_mv)["edges"][0]["behaviors"], [])
        self.assertEqual([b["behavior_id"] for b in read_json(map_mv)["edges"][1]["behaviors"]], ["b1"])

        # 4. H-07: manual override with explicit review_state={} AND re-prepare with unchanged evidence must not be overwritten.
        sdir_ov = sb.paired_session("s_override_reprep")
        sb.behavior(sdir_ov, "b1", edge_id="e1", frames=[os.path.join(src_r, "e1.png")])
        plan_ov1 = sb.judged_ready(sdir_ov, "b1", src_r, app_r)
        rev_ov1 = plan_ov1["jobs"][0]["evidence_revisions"]["b1"]
        record_behavior_verdict(
            sb.map_path(sdir_ov),
            behavior_id="b1", status="missing", verdict_note="Manual override with empty review_state.",
            review_state={},
        )
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir_ov, "b1",
                judge1_verdict="implemented", judge1_note="Old vote destination_00.png.",
                judge2_verdict="implemented", judge2_note="Old vote destination_00.png.",
                evidence_revision=rev_ov1,
            )
        plan_ov2 = sb.prepare(sdir_ov, src_r, app_r)
        rev_ov2 = plan_ov2["jobs"][0]["evidence_revisions"]["b1"]
        with self.assertRaises(ValueError):
            sb.reconcile(
                sdir_ov, "b1",
                judge1_verdict="implemented", judge1_note="Re-prepared vote without fresh obs destination_00.png.",
                judge2_verdict="implemented", judge2_note="Re-prepared vote without fresh obs destination_00.png.",
                evidence_revision=rev_ov2,
            )

        # 5. M-01: if owning edge is deleted before reconcile, reconcile must fail cleanly.
        sdir_m1 = sb.paired_session("s_map_del")
        map_m1 = os.path.join(sdir_m1, "exploration_map.json")
        init_exploration_map(map_m1)
        upsert_node(map_m1, node_id="s1", screen="home")
        upsert_edge(map_m1, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        sb.behavior(sdir_m1, "b1", edge_id="e1", frames=[os.path.join(src_r, "e1.png")])
        sb.judged_ready(sdir_m1, "b1", src_r, app_r)
        delete_edge(map_m1, "e1", prune_orphan_nodes=True)
        with self.assertRaises(KeyError):
            sb.reconcile(
                sdir_m1, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                map_path=map_m1,
            )

    def test_bundle_relocation_complete_evidence_revalidation_save_map_locking_and_no_finalize_deadlock(self) -> None:
        import shutil
        import threading
        from _autorefine import exploration_map as map_mod, primitives, report as report_mod
        from _autorefine.exploration_map import init_exploration_map, save_map, upsert_edge, upsert_node

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)

        # 1. Relocating session_dir retaining pair_jobs must refresh prompt with new evidence_revision;
        #    deleting a prompt + its manifest entry must restore the missing prompt on re-prepare.
        sdir_a = sb.paired_session("s_reloc_a")
        src_ext, app_ext = sb.capture_dirs("e1")
        sb.behavior(sdir_a, "b1", edge_id="e1", frames=[os.path.join(src_ext, "e1.png")])
        plan_a = sb.judged_ready(sdir_a, "b1", src_ext, app_ext)
        rev_a = plan_a["jobs"][0]["evidence_revisions"]["b1"]

        sdir_b = os.path.join(tmp, "s_reloc_b")
        shutil.move(sdir_a, sdir_b)
        plan_b = sb.prepare(sdir_b, src_ext, app_ext)
        rev_b = plan_b["jobs"][0]["evidence_revisions"]["b1"]
        self.assertNotEqual(rev_a, rev_b)
        with open(plan_b["jobs"][0]["judge_1_prompt"], encoding="utf-8") as fh:
            j1_text = fh.read()
        self.assertIn(rev_b, j1_text, "Reused prompt after session relocation still contained obsolete evidence_revision")
        self.assertNotIn(rev_a, j1_text)

        # Delete judge_2_prompt.md and remove its entry from bundle_manifest.json -> re-prepare must repair it.
        j2_path = plan_b["jobs"][0]["judge_2_prompt"]
        bundle_dir = os.path.dirname(j2_path)
        os.unlink(j2_path)
        bman_path = os.path.join(bundle_dir, "bundle_manifest.json")
        bman = read_json(bman_path)
        bman["files"].pop("judge_2_prompt.md", None)
        primitives.save_json(bman_path, bman)
        plan_b2 = sb.prepare(sdir_b, src_ext, app_ext)
        self.assertEqual(plan_b2["jobs"][0]["phase"], "ready_for_judges")
        self.assertTrue(os.path.isfile(plan_b2["jobs"][0]["judge_2_prompt"]), "Deleted prompt was not restored on re-prepare")

        # 2. Complete evidence revalidation on reconcile & replay:
        #    (a) source frame byte change, (b) missing app capture dir, (c) app timing-only change, (d) replay source change.
        def _setup_ready(name: str, *, timed_app: bool = False):
            sd = sb.paired_session(name)
            mp = os.path.join(sd, "exploration_map.json")
            init_exploration_map(mp)
            upsert_node(mp, node_id="s1", screen="home")
            upsert_edge(mp, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
            sc = sb.path(f"{name}_src")
            ac = sb.path(f"{name}_app")
            os.makedirs(os.path.join(sc, "e1"), exist_ok=True)
            os.makedirs(os.path.join(ac, "e1"), exist_ok=True)
            s_png = sb.png(f"{name}_src_e1.png", color="green")
            a_png = sb.png(f"{name}_app_e1.png", color="green")
            src_frame = os.path.join(sc, "e1", "t_0000ms.png")
            shutil.copy2(s_png, src_frame)
            app_frame = os.path.join(ac, "e1", "t_0000ms.png") if timed_app else os.path.join(ac, "e1.png")
            shutil.copy2(a_png, app_frame)
            sb.behavior(sd, "b1", edge_id="e1", frames=[src_frame])
            sb.observation(sd, "b1", frames=[app_frame], then_app="Verified.")
            pl = sb.prepare(sd, sc, ac)
            return sd, mp, sc, ac, pl["jobs"][0]["evidence_revisions"]["b1"]

        red_png = sb.png("alt_red_ev.png", color="red")

        # (a) Replace source frame bytes -> reconcile must fail.
        sd_src, mp_src, sc_src, _ac_src, rev_src = _setup_ready("ev_src_mut")
        shutil.copy2(red_png, os.path.join(sc_src, "e1", "t_0000ms.png"))
        with self.assertRaises(ValueError):
            sb.reconcile(
                sd_src, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_src, map_path=mp_src,
            )

        # (b) Remove app capture directory -> reconcile must fail.
        sd_rm, mp_rm, _sc_rm, ac_rm, rev_rm = _setup_ready("ev_app_rm")
        shutil.rmtree(ac_rm)
        with self.assertRaises(ValueError):
            sb.reconcile(
                sd_rm, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_rm, map_path=mp_rm,
            )

        # (c) Change app frame timing label (0000ms -> 0500ms) preserving bytes -> reconcile must fail.
        sd_tm, mp_tm, _sc_tm, ac_tm, rev_tm = _setup_ready("ev_app_timing", timed_app=True)
        os.rename(os.path.join(ac_tm, "e1", "t_0000ms.png"), os.path.join(ac_tm, "e1", "t_0500ms.png"))
        with self.assertRaises(ValueError):
            sb.reconcile(
                sd_tm, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_tm, map_path=mp_tm,
            )

        # (d) Replay after replacing source frame bytes must fail.
        sd_rp, mp_rp, sc_rp, _ac_rp, rev_rp = _setup_ready("ev_replay_src")
        sb.reconcile(
            sd_rp, "b1",
            judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
            judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
            evidence_revision=rev_rp,
        )
        shutil.copy2(red_png, os.path.join(sc_rp, "e1", "t_0000ms.png"))
        with self.assertRaises(ValueError):
            sb.reconcile(
                sd_rp, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_rp, map_path=mp_rp,
            )

        # (e) Updating edge.source_capture on live exploration_map.json after prepare must fail reconcile.
        sd_ec, mp_ec, _sc_ec, _ac_ec, rev_ec = _setup_ready("ev_edge_src_cap")
        map_mod.ExplorationMap(mp_ec).record_edge_capture(edge_id="e1", slot="source_capture", capture=red_png)
        with self.assertRaises(ValueError):
            sb.reconcile(
                sd_ec, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_ec, map_path=mp_ec,
            )

        # 3. Public save_map() must serialize against locked_file(map_path).
        sd_lk = sb.paired_session("s_save_map_lock")
        mp_lk = os.path.join(sd_lk, "exploration_map.json")
        init_exploration_map(mp_lk)
        save_started = threading.Event()
        save_finished = threading.Event()

        def _concurrent_save_map() -> None:
            save_started.set()
            save_map(mp_lk, {"nodes": [{"id": "entry", "kind": "entry"}], "edges": []})
            save_finished.set()

        with primitives.locked_file(mp_lk):
            t = threading.Thread(target=_concurrent_save_map, daemon=True)
            t.start()
            save_started.wait(timeout=2.0)
            self.assertFalse(save_finished.wait(timeout=0.15), "Public save_map() bypassed locked_file(map_path)")
        t.join(timeout=2.0)
        self.assertTrue(save_finished.is_set())

        # 4. Passing reserved session artifact (--map state.json) must be rejected before acquiring ledger locks
        #    (eliminating AB-BA lock inversion deadlock with finalize_session).
        sd_dl, _mp_dl, _sc_dl, _ac_dl, rev_dl = _setup_ready("ev_reserved_map")
        state_dl = os.path.join(sd_dl, "state.json")
        primitives.save_json(state_dl, {"version": 2, "mode": "rounds", "target_rounds": 1, "timezone": "UTC", "rounds": [], "waves": []})
        with self.assertRaises(ValueError):
            sb.reconcile(
                sd_dl, "b1",
                judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                evidence_revision=rev_dl, map_path=state_dl,
            )
        # Ensure locked_files acquires locks in canonical global order regardless of argument order.
        self.assertTrue(hasattr(primitives, "locked_files"), "primitives.locked_files global lock ordering helper is missing")

    def test_bundle_repair_and_replay_preserve_pending_tiebreaker_prompt(self) -> None:
        from _autorefine.exploration_map import init_exploration_map, upsert_edge, upsert_node

        sb = SessionBuilder(make_temp_dir(self))
        sd = sb.paired_session("s_tb_repair")
        mp = os.path.join(sd, "exploration_map.json")
        init_exploration_map(mp)
        upsert_node(mp, node_id="s1", screen="home")
        upsert_edge(mp, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        sc, ac = sb.capture_dirs("e1")
        sb.behavior(sd, "b1", edge_id="e1", frames=[os.path.join(sc, "e1.png")])
        plan = sb.judged_ready(sd, "b1", sc, ac)
        job = plan["jobs"][0]
        rev = job["evidence_revisions"]["b1"]

        # Split primary verdicts emit judge_tiebreaker_prompt.md.
        split = sb.reconcile(
            sd, "b1",
            judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
            judge2_verdict="missing", judge2_note="Mismatch on destination_00.png.",
            evidence_revision=rev, map_path=mp,
        )
        self.assertEqual(split["action"], "rejudge_once")
        tb_path = split["tiebreaker_prompt"]
        self.assertTrue(os.path.isfile(tb_path))

        # Corrupt primary bundle by removing judge_2_prompt.md and re-prepare: tiebreaker prompt must survive.
        os.unlink(job["judge_2_prompt"])
        sb.prepare(sd, sc, ac)
        self.assertTrue(os.path.isfile(job["judge_2_prompt"]))
        self.assertTrue(os.path.isfile(tb_path), "Bundle repair deleted pending judge_tiebreaker_prompt.md")

        # Even if judge_tiebreaker_prompt.md is removed before replay, replay must reconstruct it.
        os.unlink(tb_path)
        replayed = sb.reconcile(
            sd, "b1",
            judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
            judge2_verdict="missing", judge2_note="Mismatch on destination_00.png.",
            evidence_revision=rev, map_path=mp,
        )
        self.assertEqual(replayed["action"], "rejudge_once")
        self.assertTrue(os.path.isfile(replayed["tiebreaker_prompt"]), "Replay returned a missing tiebreaker prompt path")

    def test_concurrent_manual_verdict_and_reconcile_on_exploration_map_never_deadlock(self) -> None:
        import threading
        from _autorefine.audit import PairedAuditCoordinator
        from _autorefine.exploration_map import ExplorationMap, init_exploration_map, upsert_edge, upsert_node

        sb = SessionBuilder(make_temp_dir(self))
        sd = sb.paired_session("s_map_lock")
        mp = os.path.join(sd, "exploration_map.json")
        init_exploration_map(mp)
        upsert_node(mp, node_id="s1", screen="home")
        upsert_edge(mp, edge_id="e1", kind="launch", from_node="entry", to_node="s1", status="pending")
        sc, ac = sb.capture_dirs("e1")
        sb.behavior(sd, "b1", edge_id="e1", frames=[os.path.join(sc, "e1.png")])
        plan = sb.judged_ready(sd, "b1", sc, ac)
        rev = plan["jobs"][0]["evidence_revisions"]["b1"]

        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def _manual_worker() -> None:
            try:
                barrier.wait(timeout=2.0)
                for _ in range(10):
                    ExplorationMap(mp).record_verdict(behavior_id="b1", status="pending", verdict_note="reset")
            except BaseException as exc:
                errors.append(exc)

        def _reconcile_worker() -> None:
            try:
                barrier.wait(timeout=2.0)
                for _ in range(10):
                    try:
                        PairedAuditCoordinator(sd).reconcile(
                            map_path=mp, behavior_id="b1",
                            judge1_verdict="implemented", judge1_note="Verified destination_00.png.",
                            judge2_verdict="implemented", judge2_note="Verified destination_00.png.",
                            evidence_revision=rev,
                        )
                    except ValueError:
                        pass
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_manual_worker, daemon=True)
        t2 = threading.Thread(target=_reconcile_worker, daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        self.assertFalse(t1.is_alive() or t2.is_alive(), "Deadlock between manual verdict and reconcile")
        self.assertEqual(errors, [])
