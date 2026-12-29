"""Unit tests for blind observer prompt isolation, stable opaque staging, and judge prompt gating."""

from __future__ import annotations

import json
import os
import unittest

from _autorefine.exploration_map import record_app_observation
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text, write_json
from tests.support.media import make_png


class ObserverIsolationTests(unittest.TestCase):
    def test_observer_paths_hide_matching_behavior_and_edge_ids(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = os.path.join(tmp, "src_caps")
        app_caps = os.path.join(tmp, "app_caps")
        src_img = os.path.join(src_caps, "device_panel_open", "before.png")
        app_img = os.path.join(app_caps, "device_panel_open", "before.png")
        make_png(src_img)
        make_png(app_img)
        sb.behavior(
            sdir,
            "device_panel_open",
            edge_id="device_panel_open",
            frames=[src_img],
            title="Device panel opens",
            given="Canvas visible.",
            when="Click device row.",
            then_source="Panel slides in.",
        )

        plan = sb.prepare(sdir, src_caps, app_caps)
        obs_prompt_path = plan["jobs"][0]["observe_app_prompt"]
        obs_text = read_text(obs_prompt_path)

        self.assertNotIn("device_panel_open", obs_prompt_path)
        self.assertNotIn("device_panel_open", obs_text)
        self.assertRegex(obs_prompt_path, r"observer/obs_[0-9a-f]{12}_[0-9a-f]{8}/observe_app_prompt\.md$")

    def test_observer_staging_preserves_recorded_frames_across_rounds(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = os.path.join(tmp, "src_caps")
        app_caps = os.path.join(tmp, "app_caps")
        make_png(os.path.join(src_caps, "e_a.png"), color="red")
        make_png(os.path.join(app_caps, "e_a.png"), color="red")
        make_png(os.path.join(src_caps, "e_b.png"), color="blue")
        make_png(os.path.join(app_caps, "e_b.png"), color="blue")
        sb.behavior(sdir, "beh_a", edge_id="e_a", frames=[os.path.join(src_caps, "e_a.png")])
        sb.behavior(sdir, "beh_b", edge_id="e_b", frames=[os.path.join(src_caps, "e_b.png")])

        plan1 = sb.prepare(sdir, src_caps, app_caps)
        job_a = next(j for j in plan1["jobs"] if j["edge_id"] == "e_a")
        job_b_before = next(j for j in plan1["jobs"] if j["edge_id"] == "e_b")
        a_staged_frame = job_a["app_frames"][0]
        with open(a_staged_frame, "rb") as fh:
            a_original_bytes = fh.read()

        sb.observation(sdir, "beh_a", frames=[a_staged_frame], then_app="Red panel appears.")
        sb.prepare(sdir, src_caps, app_caps)
        sb.reconcile(
            sdir,
            "beh_a",
            judge1_verdict="implemented",
            judge1_note="Verified source_00_settled.png and destination_00_settled.png.",
            judge2_verdict="implemented",
            judge2_note="Verified source_00_settled.png and destination_00_settled.png.",
        )

        sb.pass_quality(sdir, "e_a")
        plan2 = sb.prepare(sdir, src_caps, app_caps)
        self.assertEqual([j["edge_id"] for j in plan2["jobs"]], ["e_b"])
        job_b_after = plan2["jobs"][0]
        self.assertEqual(job_b_after["observe_app_prompt"], job_b_before["observe_app_prompt"])
        self.assertNotEqual(os.path.dirname(job_b_after["observe_app_prompt"]), os.path.dirname(job_a["observe_app_prompt"]))
        with open(a_staged_frame, "rb") as fh:
            self.assertEqual(fh.read(), a_original_bytes)

    def test_recapturing_shared_edge_preserves_completed_evidence_and_requires_fresh_observation(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = os.path.join(tmp, "src_caps")
        app_caps = os.path.join(tmp, "app_caps")
        src_img = os.path.join(src_caps, "e_shared", "before.png")
        app_img = os.path.join(app_caps, "e_shared", "before.png")
        make_png(src_img, color="red")
        make_png(app_img, color="red")
        sb.behavior(sdir, "beh_1", edge_id="e_shared", frames=[src_img])
        sb.behavior(sdir, "beh_2", edge_id="e_shared", frames=[src_img])

        plan1 = sb.prepare(sdir, src_caps, app_caps)
        red_staged_frame = plan1["jobs"][0]["app_frames"][0]
        with open(red_staged_frame, "rb") as fh:
            red_bytes = fh.read()

        sb.observation(sdir, "beh_1", frames=[red_staged_frame], then_app="Red panel opens.")
        sb.observation(sdir, "beh_2", frames=[red_staged_frame], then_app="Red panel stays visible.")
        sb.prepare(sdir, src_caps, app_caps)
        sb.reconcile(
            sdir,
            "beh_1",
            judge1_verdict="implemented",
            judge1_note="Verified source_00_before.png and destination_00_before.png.",
            judge2_verdict="implemented",
            judge2_note="Verified source_00_before.png and destination_00_before.png.",
        )

        make_png(app_img, color="blue")
        plan2 = sb.prepare(sdir, src_caps, app_caps)
        job2 = plan2["jobs"][0]
        self.assertEqual(job2["phase"], "awaiting_app_observation")
        self.assertIsNone(job2["judge_1_prompt"])
        self.assertNotEqual(job2["app_frames"][0], red_staged_frame)
        with open(red_staged_frame, "rb") as fh:
            self.assertEqual(fh.read(), red_bytes)

    def test_observer_sanitizes_descriptive_frame_basenames_and_matches_judge_filenames(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps = os.path.join(tmp, "src_caps")
        app_caps = os.path.join(tmp, "app_caps")
        for root in (src_caps, app_caps):
            folder = os.path.join(root, "e1")
            make_png(os.path.join(folder, "panel_opens.png"))
            make_png(os.path.join(folder, "before.png"))
            make_png(os.path.join(folder, "t_0120ms.png"))
            make_png(os.path.join(folder, "-33ms.png"))
            with open(os.path.join(folder, "motion.json"), "w", encoding="utf-8") as fh:
                json.dump({"frames": ["panel_opens.png", "before.png", "t_0120ms.png", "-33ms.png"]}, fh)
        sb.behavior(
            sdir,
            "b1",
            edge_id="e1",
            frames=[os.path.join(src_caps, "e1", "before.png")],
        )

        plan = sb.prepare(sdir, src_caps, app_caps)
        obs_text = read_text(plan["jobs"][0]["observe_app_prompt"])
        self.assertNotIn("panel_opens", obs_text)
        expected = [
            "destination_00_frame.png", "destination_01_before.png",
            "destination_02_+120ms.png", "destination_03_-33ms.png",
        ]
        self.assertEqual([os.path.basename(p) for p in plan["jobs"][0]["app_frames"]], expected)

        sb.observation(sdir, "b1", frames=plan["jobs"][0]["app_frames"], then_app="Panel opens cleanly.")
        judge_plan = sb.prepare(sdir, src_caps, app_caps)
        job = judge_plan["jobs"][0]
        self.assertEqual([os.path.basename(p) for p in job["app_frames"]], expected)
        for text in (obs_text, read_text(job["judge_1_prompt"]), read_text(job["judge_2_prompt"])):
            for name in expected:
                self.assertIn(name, text)
            self.assertNotRegex(text, r"\bapp_(?:NN|\d+)_")

    def test_observer_prompt_hides_behavior_ids_and_source_frames(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        secret_id = "panel_slides_in_280ms_from_right"
        sb.behavior(
            sdir,
            secret_id,
            edge_id="e1",
            frames=[os.path.join(src_caps, "e1.png")],
            title="Slide in",
            given="Canvas visible.",
            when="Click MacBook-Air.",
            then_source="Slides in over 280 ms.",
        )

        plan = sb.prepare(sdir, src_caps, app_caps)
        job = plan["jobs"][0]
        obs_prompt_path = job["observe_app_prompt"]
        obs_dir = os.path.dirname(obs_prompt_path)
        obs_text = read_text(obs_prompt_path)

        self.assertNotIn(secret_id, obs_text)
        self.assertNotIn("280 ms", obs_text)
        for _, _, files in os.walk(obs_dir):
            for fn in files:
                self.assertFalse(fn.startswith("source_"))
                self.assertFalse(fn.startswith("judge_"))

    def test_judge_prompts_wait_for_observation(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])

        before_obs = sb.prepare(sdir, src_caps, app_caps)
        job_before = before_obs["jobs"][0]
        self.assertEqual(job_before["phase"], "awaiting_app_observation")
        self.assertIsNone(job_before["judge_1_prompt"])
        self.assertIsNone(job_before["judge_2_prompt"])
        self.assertFalse(os.path.exists(os.path.join(before_obs["jobs_root"], "judges", job_before["job_id"])))

        after_obs = sb.judged_ready(sdir, "b1", src_caps, app_caps)
        job_after = after_obs["jobs"][0]
        self.assertEqual(job_after["phase"], "ready_for_judges")
        self.assertTrue(os.path.isfile(job_after["judge_1_prompt"]))
        self.assertTrue(os.path.isfile(job_after["judge_2_prompt"]))

    def test_empty_observation_frames_are_rejected_and_never_unlock_judges(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("e1")
        sb.behavior(sdir, "b1", edge_id="e1", frames=[os.path.join(src_caps, "e1.png")])

        with self.assertRaisesRegex(ValueError, "at least one verified image"):
            record_app_observation(sb.map_path(sdir), behavior_id="b1", then_app="Panel opens.", app_frames=[])

        map_payload = read_json(sb.map_path(sdir))
        target_edge = next(e for e in map_payload["edges"] if e["id"] == "e1")
        target_edge["behaviors"][0]["app_observation"] = {"then_app": "Forged frameless observation.", "frames": []}
        write_json(sb.map_path(sdir), map_payload)

        plan = sb.prepare(sdir, src_caps, app_caps)
        self.assertEqual(plan["jobs"][0]["phase"], "awaiting_app_observation")
        self.assertIsNone(plan["jobs"][0]["judge_1_prompt"])
