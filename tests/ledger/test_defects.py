"""Unit tests for standalone defects ledger (`defects.json`) in _autorefine.ledger."""

from __future__ import annotations

import unittest

from _autorefine.ledgers import init_defects_file, load_defects, record_defect, summarize_defects

from tests.support.files import make_temp_dir, read_json, write_json
from tests.support.builders import SessionBuilder


class DefectsLedgerTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = make_temp_dir(self)
        self.builder = SessionBuilder(tmp)
        self.defects_path = self.builder.path("session", "defects.json")

    def test_reinitializing_preserves_defects_creation_date_and_schema_version(self) -> None:
        record_defect(self.defects_path, defect_id="toolbar_clip", title="Toolbar clips")
        saved = read_json(self.defects_path)
        saved["created_at"] = "2024-01-02T03:04:05Z"
        saved["schema_version"] = 7
        write_json(self.defects_path, saved)

        result = init_defects_file(self.defects_path)

        stored = read_json(self.defects_path)
        for field in ("defects", "created_at", "schema_version"):
            self.assertEqual(result[field], saved[field])
            self.assertEqual(stored[field], saved[field])

    def test_record_open_and_fix_preserves_before_evidence(self) -> None:
        init_defects_file(self.defects_path)
        before_png = self.builder.png("before.png", color="red")
        after_png = self.builder.png("after.png", color="green")

        opened = record_defect(
            self.defects_path,
            defect_id="toolbar_clip",
            title="Toolbar pills clip at narrow width",
            category="static",
            severity="high",
            status="open",
            node_ids=["s2"],
            behavior_ids=["detail_adapts_dark_compact"],
            before_frame=before_png,
            before_annotations=[{"x": 0.62, "y": 0.02, "w": 0.35, "h": 0.07, "label": "Clipped pills"}],
        )
        self.assertEqual(opened["status"], "open")
        self.assertEqual(opened["node_ids"], ["s2"])

        fixed = record_defect(
            self.defects_path,
            defect_id="toolbar_clip",
            status="fixed",
            after_frame=after_png,
            what_changed=["Toolbar pills collapse spacing cleanly at compact widths."],
            fix_summary="Add compact breakpoint below 820pt.",
            changed_files=["Sources/Toolbar.swift"],
        )
        self.assertEqual(fixed["status"], "fixed")
        self.assertEqual(fixed["before"]["frame"], before_png)
        self.assertEqual(fixed["after"]["frame"], after_png)
        self.assertEqual(len(load_defects(self.defects_path)), 1)
        summary = summarize_defects(self.defects_path)
        self.assertEqual(summary["fixed_count"], 1)
        self.assertEqual(summary["open_count"], 0)

    def test_fixed_requires_after_media(self) -> None:
        with self.assertRaises(ValueError):
            record_defect(
                self.defects_path,
                defect_id="missing_after",
                title="Missing after evidence",
                status="fixed",
            )


if __name__ == "__main__":
    unittest.main()
