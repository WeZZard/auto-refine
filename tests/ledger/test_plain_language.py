"""Unit tests for quote-aware plain-language behavior text validation in _autorefine.ledger."""

from __future__ import annotations

import unittest

from _autorefine.ledgers import validate_plain_behavior_text


class PlainLanguageValidationTests(unittest.TestCase):
    def test_dom_and_css_syntax_is_rejected(self) -> None:
        leaked_inputs = [
            ("when", "Click button.primary", False),
            ("then_source", "Open <dialog> element.", False),
            ("when", 'Press [role="tab"]', False),
            ("then_source", "A .ui menu opens.", False),
            ("motion_summary", ".inspector 280ms", True),
        ]
        for field_name, text, allow_empty in leaked_inputs:
            with self.subTest(field_name=field_name, text=text):
                with self.assertRaises(ValueError):
                    validate_plain_behavior_text(text, field_name, allow_empty=allow_empty)

    def test_quoted_visible_text_is_allowed(self) -> None:
        when_text = 'You click the "#general" channel row.'
        then_text = 'The header title updates to "#general".'
        self.assertEqual(validate_plain_behavior_text(when_text, "when"), when_text)
        self.assertEqual(validate_plain_behavior_text(then_text, "then_source"), then_text)


if __name__ == "__main__":
    unittest.main()
