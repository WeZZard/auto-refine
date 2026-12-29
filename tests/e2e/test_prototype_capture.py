"""Pass locked prototype evidence between the installed capture and discovery skills."""

from __future__ import annotations

import json
import os
import subprocess
import unittest

from _autorefine.session import lock_source_artifact

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, sha256_file, write_json
from tests.support.paths import FIXTURES_HTML_DIR, PLUGINS_DIR
from tests.support.processes import command_env, run_python


class PrototypeCaptureTests(unittest.TestCase):
    def test_behavior_inherits_ordered_frames_from_ui_capture(self) -> None:
        builder = SessionBuilder(make_temp_dir(self))
        html = os.path.join(FIXTURES_HTML_DIR, "slide_panel.html")
        session = builder.paired_session(source_paths=[html])
        lock_source_artifact(session, html)
        spec = read_json(os.path.join(FIXTURES_HTML_DIR, "fixture_spec.json"))
        del spec["html"]  # Use the entry in the session lock.
        spec_path = write_json(builder.path("spec.json"), spec)

        skills = os.path.join(PLUGINS_DIR, "codex", "skills")
        capture = os.path.join(skills, "ui-capture", "scripts")
        discovery = os.path.join(skills, "auto-refine", "scripts", "autorefine.py")
        out = os.path.join(session, "source", "captures", "attempt-1")
        recorded = subprocess.run(
            ["node", os.path.join(capture, "web_capture", "html_capture.mjs"),
             "--session-dir", session, "--spec", spec_path, "--out", out, "--scenario", "panel_close"],
            env=command_env(), capture_output=True, text=True, check=False,
        )
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        folder = json.loads(recorded.stdout)["results"][0]["out_dir"]
        checked = run_python(
            os.path.join(capture, "autorefine.py"), "capture", "check-inputs",
            "--input-events", os.path.join(folder, "input_events.jsonl"),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        motion = read_json(os.path.join(folder, "motion.json"))
        self.assertFalse(motion["truncated"])
        self.assertGreater(len(motion["frames"]), 2)
        paths = [os.path.join(folder, name) for name in motion["frames"]]
        frames = [os.path.relpath(path, session) for path in paths]

        builder.ensure_edge(session, "panel_close")
        edge = ("--session-dir", session, "--edge-id", "panel_close")
        attached = run_python(
            discovery, "exploration-map", "record-capture", *edge,
            "--slot", "source_capture", "--capture-json", json.dumps({"frames": frames}),
        )
        self.assertEqual(attached.returncode, 0, attached.stderr)
        self.assertFalse(json.loads(attached.stdout).get("initial_capture"))
        behavior = run_python(
            discovery, "exploration-map", "upsert-behavior", *edge,
            "--behavior-id", "close_inspector", "--title", "Close the inspector",
            "--given", "The inspector is open.", "--when", "I click Close.",
            "--then-source", "The inspector slides out of view.",
        )
        self.assertEqual(behavior.returncode, 0, behavior.stderr)
        evidence = json.loads(behavior.stdout)["source_evidence"]
        self.assertEqual(evidence["frames"], frames)
        self.assertEqual(evidence["frame_sha256s"], [sha256_file(path) for path in paths])
