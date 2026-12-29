"""Well-known repository paths used by tests."""

from __future__ import annotations

import os

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CORE_DIR = os.path.join(REPO_ROOT, "core")
SCRIPTS_DIR = os.path.join(CORE_DIR, "scripts")
AUTOREFINE_DIR = os.path.join(SCRIPTS_DIR, "_autorefine")
PROMPTS_DIR = os.path.join(CORE_DIR, "prompts")
PROBES_DIR = os.path.join(CORE_DIR, "probes")
PLUGINS_DIR = os.path.join(REPO_ROOT, "plugins")
TOOLS_DIR = os.path.join(REPO_ROOT, "tools")
TESTS_DIR = os.path.join(REPO_ROOT, "tests")
FIXTURES_HTML_DIR = os.path.join(TESTS_DIR, "fixtures", "html")
WEB_CAPTURE_MJS = os.path.join(SCRIPTS_DIR, "web_capture", "html_capture.mjs")

PLATFORMS = ("antigravity", "claude-code", "codex", "pi")
