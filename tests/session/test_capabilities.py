"""Unit tests for driver classification (Web, macOS, iOS/iPadOS) and capture capability checks."""

from __future__ import annotations

import os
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
from tests.support.files import make_temp_dir, read_json, write_json, write_text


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
        self.tmp = make_temp_dir(self)
        self.builder = SessionBuilder(self.tmp)
        if _PLAYWRIGHT_NODE_PATH:
            existing = os.environ.get("NODE_PATH", "")
            merged = _PLAYWRIGHT_NODE_PATH + (os.pathsep + existing if existing else "")
            patcher = patch.dict(os.environ, {"NODE_PATH": merged})
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_explicit_driver_override_resolves_product_source(self) -> None:
        brief = init_or_update_brief(
            self.builder.path("session", "brief.json"),
            source_kind="product",
            source_paths=[self.tmp],
            self_reference=False,
            instructions=["Port Mac app to iPad."],
            destination_name="MyApp",
            destination_target="MyAppPad",
            destination_platform="iPadOS",
            destination_version="27",
        )
        result = check_session_capabilities(brief, skip_live_doctor=True, source_driver="macos")
        self.assertTrue(result["ready"], f"Expected ready capability result: {result}")
        self.assertEqual(result["source"]["family"], "macos")
        self.assertEqual(result["destination"]["family"], "ipados")

    def test_skipped_live_doctor_is_preliminary(self) -> None:
        brief = init_or_update_brief(
            self.builder.path("session", "brief.json"),
            source_kind="product",
            self_reference=True,
            destination_platform="macOS",
            destination_version="27",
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
            "--target-version", "27",
        )
        brief_path = boot["brief_path"]
        brief = init_or_update_brief(brief_path, destination_platform="Android", destination_version="16")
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
        proto_html = write_text(self.builder.path("prototype.html"), "<p>Proto</p>")
        future_project = self.builder.path("not_created_yet", "MyMacApp")
        brief = init_or_update_brief(
            self.builder.path("session", "brief.json"),
            source_kind="prototype",
            source_paths=[proto_html],
            instructions=["Build a macOS app from scratch."],
            destination_name="MyMacApp",
            destination_target="MyMacApp",
            destination_platform="macOS",
            destination_version="27",
            project_path=future_project,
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

    def test_web_platform_is_classified_as_web(self) -> None:
        self.assertEqual(classify_runtime_family("Web"), "web")
        brief = init_or_update_brief(
            self.builder.path("web_session", "brief.json"),
            source_kind="product",
            self_reference=True,
            destination_platform="Web",
        )
        result = check_session_capabilities(brief, workspace_dir=self.tmp, skip_live_doctor=True)
        self.assertTrue(result["ready"], f"Expected Web to be ready: {result}")
        self.assertEqual(result["destination"]["family"], "web")
        self.assertEqual(result["destination"]["driver"], "playwright")
        self.assertIsNone(result["destination"]["recorder"])


if __name__ == "__main__":
    unittest.main()
