"""CLI smoke tests for `behaviors.py`."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.media import make_png
from tests.support.processes import run_cli_json


class BehaviorsCliTests(unittest.TestCase):
    def test_init_upsert_observe_and_summarize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = os.path.join(tmp, "session")
            os.makedirs(sdir, exist_ok=True)
            src_png = make_png(os.path.join(tmp, "src.png"), color="green")
            app_png = make_png(os.path.join(tmp, "app.png"), color="blue")

            run_cli_json("autorefine.py", "behaviors", "init", "--session-dir", sdir)
            run_cli_json(
                "autorefine.py", "behaviors",
                "upsert",
                "--session-dir", sdir,
                "--behavior-id", "panel_open",
                "--edge-id", "e1",
                "--title", "Panel opens",
                "--environment-json", '{"appearance":"light"}',
                "--dataset-id", "standard",
                "--given", "Home screen is visible.",
                "--when", "You click the device row.",
                "--then-source", "The detail panel opens.",
                "--source-frames", src_png,
            )
            run_cli_json(
                "autorefine.py", "behaviors",
                "record-app-observation",
                "--session-dir", sdir,
                "--behavior-id", "panel_open",
                "--then-app", "The detail panel slides open.",
                "--app-frames", app_png,
            )
            payload = run_cli_json("autorefine.py", "behaviors", "summarize", "--session-dir", sdir)
            self.assertEqual(payload["total"], 1)
            self.assertEqual(payload["remaining_count"], 1)
