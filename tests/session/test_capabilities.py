"""Unit tests for platform runtime classification and capture capability checks."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from _autorefine.session import (
    SessionIntegrityError,
    check_session_capabilities,
    classify_runtime_family,
    evaluate_state,
    init_or_update_brief,
)

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, write_json, write_text


def _playwright_node_path() -> str:
    npx_root = os.path.expanduser("~/.npm/_npx")
    if os.path.isdir(npx_root):
        for dirpath, dirnames, _ in os.walk(npx_root):
            if "playwright" in dirnames and os.path.basename(dirpath) == "node_modules":
                return dirpath
    return ""


_PLAYWRIGHT_NODE_PATH = _playwright_node_path()


class CapabilitiesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.builder = SessionBuilder(self.tmp)
        if _PLAYWRIGHT_NODE_PATH:
            existing = os.environ.get("NODE_PATH", "")
            merged = _PLAYWRIGHT_NODE_PATH + (os.pathsep + existing if existing else "")
            self.enterContext(patch.dict(os.environ, {"NODE_PATH": merged}))

    def test_app_source_with_platform_is_supported(self) -> None:
        brief = init_or_update_brief(
            self.builder.path("session", "brief.json"),
            source_kind="app",
            source_platform="macOS AppKit",
            source_path=self.tmp,
            self_reference=False,
            instructions=["Port Mac app to iPad."],
            target_platform="iPadOS",
            target_version="27",
            ui_technology="UIKit",
        )
        result = check_session_capabilities(brief, skip_live_doctor=True)
        self.assertTrue(result["ready"], f"Expected ready capability result: {result}")
        self.assertEqual(result["product_a"]["family"], "macos")
        self.assertEqual(result["product_b"]["family"], "ipados")

    def test_skipped_live_doctor_is_preliminary(self) -> None:
        brief = init_or_update_brief(
            self.builder.path("session", "brief.json"),
            self_reference=True,
            target_platform="macOS",
            target_version="27",
            ui_technology="AppKit",
        )
        result = check_session_capabilities(brief, skip_live_doctor=True)
        self.assertTrue(result["ready"])
        self.assertFalse(result["verified"])
        self.assertTrue(result["preliminary"])

    def test_failed_capability_gate_blocks_continue(self) -> None:
        config_path = self.builder.project()
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "2",
            "--target-version", "27", "--ui-technology", "AppKit",
        )
        brief_path = boot["brief_path"]
        self.assertIsNotNone(brief_path)
        assert brief_path is not None

        brief = init_or_update_brief(brief_path, target_platform="Android", target_version="16")
        capabilities = check_session_capabilities(brief, skip_live_doctor=True)
        self.assertFalse(capabilities["ready"])

        brief["capabilities"] = capabilities
        write_json(brief_path, brief)

        with self.assertRaises(SessionIntegrityError):
            evaluate_state(
                read_json(boot["state_path"]),
                None,
                for_wave=True,
                session_dir=boot["session_dir"],
            )

    def test_missing_project_path_uses_workspace_dir(self) -> None:
        proto_html = write_text(self.builder.path("wireframe.html"), "<p>Wireframe</p>")
        future_project = self.builder.path("not_created_yet", "MyMacApp")
        brief = init_or_update_brief(
            self.builder.path("session", "brief.json"),
            source_kind="html_wireframe",
            source_path=proto_html,
            self_reference=False,
            instructions=["Build a macOS app from scratch."],
            target_platform="macOS",
            target_version="27",
            ui_technology="AppKit",
            project_path=future_project,
            created_from_scratch=True,
        )

        missing_dir_result = check_session_capabilities(
            brief,
            workspace_dir=future_project,
            skip_live_doctor=True,
        )
        self.assertTrue(missing_dir_result["ready"], f"Expected ready with missing project path: {missing_dir_result}")

        override_result = check_session_capabilities(
            brief,
            workspace_dir=self.tmp,
            skip_live_doctor=True,
        )
        self.assertTrue(override_result["ready"], f"Expected ready with workspace override: {override_result}")

    def test_web_react_is_classified_as_web_html(self) -> None:
        self.assertEqual(classify_runtime_family("Web", ui_technology="React"), "web_html")
        brief = init_or_update_brief(
            self.builder.path("web_session", "brief.json"),
            self_reference=True,
            target_platform="Web",
            target_version="ES2026",
            ui_technology="React",
        )
        result = check_session_capabilities(brief, workspace_dir=self.tmp, skip_live_doctor=True)
        self.assertTrue(result["ready"], f"Expected Web + React to be ready: {result}")
        self.assertEqual(result["product_b"]["family"], "web_html")


if __name__ == "__main__":
    unittest.main()
