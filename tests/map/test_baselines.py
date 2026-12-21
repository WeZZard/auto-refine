"""Unit tests for exploration map baseline and source reference recording in _autorefine.map."""

from __future__ import annotations

import tempfile
import unittest

from _autorefine.map import record_baseline

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, write_text


class BaselineEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(tmp)
        self.map_path = self.builder.exploration_map(self.builder.path("session", "exploration_map.json"))

    def test_non_image_source_frame_is_rejected(self) -> None:
        overview_png = self.builder.png("real.png")
        not_an_image = write_text(self.builder.path("notes.txt"), "not an image")

        with self.assertRaises(ValueError):
            record_baseline(self.map_path, "p1", overview_png, source_frame=not_an_image)

        stored = read_json(self.map_path)
        self.assertIsNone(stored["paths"][0]["baseline"])

    def test_repeated_baseline_keeps_first_source_reference(self) -> None:
        first_source = self.builder.png("src_first.png", color="green")
        second_source = self.builder.png("src_second.png", color="red")
        app_baseline = self.builder.png("app_base.png", color="blue")

        first = record_baseline(self.map_path, "p1", app_baseline, source_frame=first_source)
        second = record_baseline(self.map_path, "p1", second_source, source_frame=second_source)

        self.assertFalse(first["preserved"])
        self.assertTrue(second["preserved"])
        path_entry = read_json(self.map_path)["paths"][0]
        self.assertEqual(path_entry["baseline"]["overview_frame"], app_baseline)
        self.assertEqual(path_entry["source_reference"]["overview_frame"], first_source)


if __name__ == "__main__":
    unittest.main()
