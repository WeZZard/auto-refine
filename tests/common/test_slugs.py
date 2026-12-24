"""Unit tests for slug validation in _autorefine.common."""

from __future__ import annotations

import unittest

from _autorefine.primitives import validate_slug


class SlugValidationTests(unittest.TestCase):
    def test_validate_slug_rejects_path_traversal(self) -> None:
        with self.assertRaises(ValueError):
            validate_slug("../escape", "scenario_id")

    def test_validate_slug_rejects_empty_value(self) -> None:
        with self.assertRaises(ValueError):
            validate_slug("   ", "scenario_id")

    def test_validate_slug_accepts_normal_slug(self) -> None:
        self.assertEqual(validate_slug("panel_open-2", "scenario_id"), "panel_open-2")


if __name__ == "__main__":
    unittest.main()
