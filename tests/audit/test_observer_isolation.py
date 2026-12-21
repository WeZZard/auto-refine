"""Unit tests for blind observer prompt isolation and judge prompt gating."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.builders import SessionBuilder
from tests.support.files import read_text


class ObserverIsolationTests(unittest.TestCase):
    def test_observer_prompt_hides_behavior_ids_and_source_frames(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("sc1")
        secret_id = "panel_slides_in_280ms_from_right"
        sb.behavior(
            sdir,
            secret_id,
            scenario_id="sc1",
            frames=[os.path.join(src_caps, "sc1.png")],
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
                self.assertFalse(fn.startswith("source_"), f"Source frame {fn} sits in observer directory")
                self.assertFalse(fn.startswith("judge_"), f"Judge prompt {fn} sits in observer directory")

    def test_judge_prompts_wait_for_observation(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session")
        src_caps, app_caps = sb.capture_dirs("sc1")
        sb.behavior(sdir, "b1", scenario_id="sc1", frames=[os.path.join(src_caps, "sc1.png")])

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
