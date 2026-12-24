"""Unit tests for per-target committed baselines, manifest.json, and gitignore rules."""

from __future__ import annotations

import os
import tempfile
import unittest

from _autorefine.common import ensure_auto_refine_gitignore
from _autorefine.session import (
    bank_baseline,
    compute_incremental_scope,
    init_or_update_brief,
    record_baseline_divergence,
    resolve_baseline_path,
    write_session_manifest,
)
from tests.support.builders import SessionBuilder
from tests.support.files import read_json, read_text, write_text


class BaselinesAndManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.sb = SessionBuilder(self.tmp)

    def test_per_target_baselines_and_gitignore_rules(self) -> None:
        proj = self.sb.path("apps", "calendar")
        os.makedirs(proj, exist_ok=True)
        proto_html = write_text(self.sb.path("proto", "index.html"), "<h1>v1</h1>")
        sdir = self.sb.path("apps", "calendar", ".auto-refine", "runs", "s1")
        os.makedirs(sdir, exist_ok=True)

        brief = init_or_update_brief(
            os.path.join(sdir, "brief.json"),
            source_kind="prototype",
            source_paths=[proto_html],
            instructions=["Build CalendarMac."],
            destination_name="Calendar",
            project_path=proj,
            destination_target="CalendarMac",
            destination_platform="macOS",
            destination_version="27",
        )
        b_path = resolve_baseline_path(proj, "CalendarMac", "macOS")
        self.assertTrue(b_path.endswith("apps/calendar/.auto-refine/baselines/calendarmac-macos.json"))

        banked = bank_baseline(sdir, brief, completed=True, watch_paths=["apps/calendar", "packages/design-system"])
        self.assertEqual(banked["baseline_path"], b_path)
        self.assertTrue(banked["completed"])

        gi = ensure_auto_refine_gitignore(b_path)
        assert gi is not None
        gi_text = read_text(gi)
        self.assertIn("!baselines/", gi_text)
        self.assertIn("!baselines/*.json", gi_text)

        # Unchanged standalone prototype reports no source delta.
        scope_clean = compute_incremental_scope(b_path, brief)
        self.assertTrue(scope_clean["has_baseline"])
        self.assertFalse(scope_clean["source_changed"])

        # Editing prototype triggers incremental source_changed via SHA-256 fallback.
        write_text(proto_html, "<h1>v2</h1>")
        scope_dirty = compute_incremental_scope(b_path, brief)
        self.assertTrue(scope_dirty["source_changed"])
        self.assertIn(os.path.abspath(proto_html), scope_dirty["changed_source_files"])

        record_baseline_divergence(
            b_path,
            divergence_id="compact_toolbar",
            summary="Toolbar pills collapse cleanly at narrow widths.",
            edge_id="e2",
        )
        self.assertEqual(len(read_json(b_path)["divergences"]), 1)

    def test_manifest_wires_ephemeral_run_artifacts(self) -> None:
        sdir = self.sb.paired_session("run_session")
        write_text(os.path.join(sdir, "source", "environment.json"), '{"schema_version": 1, "controls": []}')
        write_text(os.path.join(sdir, "source", "data_schema.json"), '{"type": "object"}')
        write_text(os.path.join(sdir, "source", "datasets", "standard.json"), '{"devices": []}')
        write_text(os.path.join(sdir, "source", "data_flow.json"), '{"schema_version": 1, "flows": []}')

        manifest = write_session_manifest(sdir, baseline_ref=".auto-refine/baselines/app-macos.json")
        self.assertEqual(manifest["baseline_ref"], ".auto-refine/baselines/app-macos.json")
        arts = manifest["artifacts"]
        self.assertEqual(arts["brief"], "brief.json")
        self.assertEqual(arts["behaviors"], "behaviors.json")
        self.assertEqual(arts["defects"], "defects.json")
        self.assertEqual(arts["environment"], "source/environment.json")
        self.assertEqual(arts["data_schema"], "source/data_schema.json")
        self.assertEqual(arts["datasets"], ["source/datasets/standard.json"])
        self.assertEqual(arts["data_flow"], "source/data_flow.json")

    def test_legacy_readonly_gitignore_upgrade_raises_permission_error(self) -> None:
        auto_dir = self.sb.path("readonly_repo", ".auto-refine")
        gi_path = write_text(os.path.join(auto_dir, ".gitignore"), "*\n")
        os.chmod(gi_path, 0o444)
        self.addCleanup(lambda: os.path.exists(gi_path) and os.chmod(gi_path, 0o644))

        with self.assertRaises(PermissionError):
            ensure_auto_refine_gitignore(os.path.join(auto_dir, "baselines", "app.json"))

    def test_upgraded_readonly_gitignore_does_not_require_write_access(self) -> None:
        auto_dir = self.sb.path("upgraded_readonly_repo", ".auto-refine")
        gi_path = write_text(
            os.path.join(auto_dir, ".gitignore"),
            "*\n!.gitignore\n!baselines/\n!baselines/*.json\n",
        )
        os.chmod(gi_path, 0o444)
        self.addCleanup(lambda: os.path.exists(gi_path) and os.chmod(gi_path, 0o644))

        result = ensure_auto_refine_gitignore(os.path.join(auto_dir, "baselines", "app.json"))
        self.assertEqual(result, os.path.abspath(gi_path))
