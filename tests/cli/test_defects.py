"""CLI smoke tests for `defects.py`."""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.support.media import make_png
from tests.support.processes import run_cli_json


class DefectsCliTests(unittest.TestCase):
    def test_record_preserves_omitted_lists_and_clears_explicitly_empty_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            record = ("autorefine.py", "defects", "record", "--session-dir", tmp, "--defect-id", "clip")
            run_cli_json(
                *record, "--title", "Toolbar clips", "--edge-ids", "e1, e2",
                "--what-changed-json", '["Reduce spacing"]', "--what-changed", "Wrap labels",
                "--before-annotations-json", '[{"label":"Clipped"}]',
            )
            edited = run_cli_json(*record, "--severity", "high")
            self.assertEqual(edited["edge_ids"], ["e1", "e2"])
            self.assertEqual(edited["what_changed"], ["Reduce spacing", "Wrap labels"])
            self.assertEqual(edited["before"]["annotations"][0]["label"], "Clipped")

            cleared = run_cli_json(
                *record, "--edge-ids", "", "--what-changed-json", "[]", "--before-annotations-json", "[]",
            )
            self.assertEqual(cleared["edge_ids"], [])
            self.assertEqual(cleared["what_changed"], [])
            self.assertEqual(cleared["before"]["annotations"], [])

    def test_record_list_and_summarize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sdir = os.path.join(tmp, "session")
            os.makedirs(sdir, exist_ok=True)
            before_png = make_png(os.path.join(tmp, "before.png"), color="red")
            after_png = make_png(os.path.join(tmp, "after.png"), color="green")

            run_cli_json(
                "autorefine.py", "defects",
                "record",
                "--session-dir", sdir,
                "--defect-id", "toolbar_clip",
                "--title", "Toolbar clips at narrow width",
                "--node-ids", "s2",
                "--behavior-ids", "detail_compact",
                "--before-frame", before_png,
                "--before-annotations-json", '[{"x":0.6,"y":0.02,"w":0.35,"h":0.07,"label":"Clipped"}]',
            )
            run_cli_json(
                "autorefine.py", "defects",
                "record",
                "--session-dir", sdir,
                "--defect-id", "toolbar_clip",
                "--status", "fixed",
                "--after-frame", after_png,
                "--what-changed", "Toolbar pills collapse spacing cleanly at narrow widths.",
            )
            payload = run_cli_json("autorefine.py", "defects", "summarize", "--session-dir", sdir)
            self.assertEqual(payload["fixed_count"], 1)
            self.assertEqual(payload["open_count"], 0)
