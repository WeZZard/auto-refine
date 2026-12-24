"""Unit tests for content-addressed design guideline caching and `(platform, version)` matching."""

from __future__ import annotations

import unittest

from _autorefine.session import (
    guideline_matches_target,
    init_or_update_brief,
    save_guideline_page,
)

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, sha256_file, write_json


class GuidelinesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_temp_dir(self)
        self.builder = SessionBuilder(self.tmp)
        self.guidelines_root = self.builder.path("guidelines")

    def test_invalid_url_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            save_guideline_page(
                guidelines_root=self.guidelines_root,
                platform="macOS",
                version="26",
                title="HIG",
                url="not-a-url",
                content="abc",
            )

    def test_recorded_hash_matches_saved_bytes(self) -> None:
        entry = save_guideline_page(
            guidelines_root=self.guidelines_root,
            platform="macOS",
            version="26",
            title="Materials",
            slug="materials",
            url="https://developer.apple.com/design/human-interface-guidelines/materials",
            content="Content without trailing newline",
        )
        self.assertEqual(sha256_file(entry["saved_path"]), entry["sha256"])

    def test_revisions_are_immutable(self) -> None:
        first = save_guideline_page(
            guidelines_root=self.guidelines_root,
            platform="macOS",
            version="26",
            title="Materials",
            slug="materials",
            url="https://developer.apple.com/design/human-interface-guidelines/materials",
            content="Content without trailing newline",
        )
        second = save_guideline_page(
            guidelines_root=self.guidelines_root,
            platform="macOS",
            version="26",
            title="Materials",
            slug="materials",
            url="https://developer.apple.com/design/human-interface-guidelines/materials",
            content="Updated materials guidance revision two",
        )
        self.assertEqual(sha256_file(first["saved_path"]), first["sha256"])
        self.assertNotEqual(first["saved_path"], second["saved_path"])

    def test_version_change_clears_guidelines(self) -> None:
        brief_path = self.builder.path("session", "brief.json")
        brief = init_or_update_brief(
            brief_path,
            source_kind="product",
            self_reference=True,
            destination_platform="macOS",
            destination_version="26",
        )
        entry = save_guideline_page(
            guidelines_root=self.guidelines_root,
            platform="macOS",
            version="26",
            title="Materials",
            slug="materials",
            url="https://developer.apple.com/design/human-interface-guidelines/materials",
            content="Materials guidance for macOS 26",
        )
        self.assertTrue(guideline_matches_target(entry, brief["destination"]))
        brief["guidelines"] = [entry]
        write_json(brief_path, brief)

        updated = init_or_update_brief(brief_path, destination_version="27")
        self.assertEqual(updated["guidelines"], [])
        self.assertEqual(read_json(brief_path)["guidelines"], [])

    def test_guideline_matches_target_accepts_original_keyword_parameter(self) -> None:
        self.assertTrue(
            guideline_matches_target(
                g={"platform": "macOS", "version": "26"},
                target={"platform": "macOS", "version": "26"},
            )
        )


if __name__ == "__main__":
    unittest.main()
