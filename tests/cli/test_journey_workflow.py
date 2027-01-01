"""Exercise the workflow through packaged commands, including the automatic milestone."""

from __future__ import annotations

import json
import os
import unittest

from tests.support.builders import SessionBuilder, quality_vote
from tests.support.files import make_temp_dir, read_json, write_json
from tests.support.paths import PLUGINS_DIR
from tests.support.processes import run_python


class JourneyWorkflowCliTests(unittest.TestCase):
    def test_packaged_cli_dispatches_and_verifies_all_steps_without_round_commands(self) -> None:
        sb = SessionBuilder(make_temp_dir(self))
        session = sb.paired_session()
        sb.ensure_edge(session)
        cli = os.path.join(PLUGINS_DIR, "codex", "skills", "auto-refine", "scripts", "autorefine.py")

        def ar(group: str, cmd: str, *args: str) -> dict:
            result = run_python(cli, group, cmd, "--session-dir", session, *args)
            self.assertEqual(result.returncode, 0, f"{cmd} {result.stdout} {result.stderr}")
            return json.loads(result.stdout)

        def graph(cmd: str, *args: str) -> dict:
            return ar("exploration-map", cmd, *args)

        ar("session", "init-state", "--mode", "rounds", "--rounds", "2")
        graph("upsert-edge", "--edge-id", "back", "--kind", "ui_action", "--from-node", "s1", "--to-node", "s0",
              "--action", "Close panel")
        for eid in ("e1", "back"):
            graph("set-review", "--edge-id", eid, "--goal", "refine", "--given", "The window is visible.",
                  "--when", "Press the button.", "--expectation", "The inspector changes visibility.")
        graph("upsert-journey", "--journey-id", "toggle", "--title", "Toggle inspector", "--edge-ids", "e1,back")
        self.assertEqual(graph("list-journeys", "--unclaimed")["total"], 1)
        claim = graph("claim-task", "--task-id", "t1", "--agent-name", "Builder", "--agent-id", "worker-1",
                      "--journey-ids", "toggle")
        self.assertEqual(ar("session", "status")["tasks"], [claim])
        owner = ("--task-id", "t1", "--agent-id", "worker-1", "--claim-id", claim["claim_id"])
        graph("touch-task", *owner)
        result_path = write_json(sb.path("result.json"), {"toggle": {"outcome": "changed", "summary": "Added dismissal."}})
        graph("submit-task", *owner, "--results-json", result_path)
        self.assertFalse(graph("list-tasks")["tasks"])
        self.assertEqual(ar("session", "check", "--for-wave")["progress"]["phase"], "integrate")
        self.assertEqual(graph("attach-build", "--build-id", "b1")["round_id"], "r1")
        for idx, eid in enumerate(("e1", "back"), 1):
            capture = sb.png("ui", eid + ".png")
            scope = ("--build-id", "b1", "--journey-id", "toggle", "--step", str(idx))
            inputs = (*scope, "--app-captures", os.path.dirname(capture))
            observer = ar("audit", "prepare", *inputs)["jobs"][0]
            graph("record-app-observation", *scope, "--edge-id", eid, "--then-app", "The inspector slides.",
                  "--app-frames", ",".join(observer["app_frames"]))
            plan = ar("audit", "prepare", *inputs)
            for check in plan["jobs"][0]["checks"]:
                payload = json.dumps({"checks": [quality_vote(check)]})
                ar("audit", "reconcile", "--jobs-dir", plan["jobs_root"], "--item-id", check["item_id"],
                   "--judge1-json", payload, "--judge2-json", payload)
            self.assertEqual(len(read_json(sb.path("session", "state.json"))["rounds"]), idx - 1)
        status = ar("session", "check", "--for-wave")
        self.assertEqual((status["passed_rounds"], status["recommended_wave_size"]), (1, 1))
        self.assertEqual(status["progress"]["phase"], "prepare_baseline")
        self.assertEqual(graph("inspect-journey", "--journey-id", "toggle")["verified_iterations"], 1)
