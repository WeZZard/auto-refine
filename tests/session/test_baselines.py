"""Unit tests for per-target committed baselines, manifest.json, and gitignore rules."""

from __future__ import annotations

import os
import unittest

from _autorefine.primitives import ensure_auto_refine_gitignore
from _autorefine.session import (
    bank_baseline,
    compute_incremental_scope,
    init_or_update_brief,
    record_baseline_divergence,
    resolve_baseline_path,
    write_session_manifest,
)
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text, write_text


class BaselinesAndManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_temp_dir(self)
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
        self.assertEqual(arts["exploration_map"], "exploration_map.json")
        self.assertNotIn("behaviors", arts)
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

    def test_baseline_banks_locked_source_provenance_and_detects_changed_source_selection(self) -> None:
        from _autorefine.session import SourceLocker

        proj = self.sb.path("apps", "notes")
        os.makedirs(proj, exist_ok=True)
        proto_a = write_text(self.sb.path("protos", "a.html"), "<h1>Version A1</h1>")
        proto_b = write_text(self.sb.path("protos", "b.html"), "<h1>Completely Different B</h1>")
        sdir = self.sb.path("apps", "notes", ".auto-refine", "runs", "s_prov")
        os.makedirs(sdir, exist_ok=True)
        brief_path = os.path.join(sdir, "brief.json")

        init_or_update_brief(
            brief_path,
            source_kind="prototype",
            source_paths=[proto_a],
            instructions=["Build Notes."],
            destination_name="Notes",
            project_path=proj,
            destination_target="NotesMac",
            destination_platform="macOS",
            destination_version="27",
        )
        SourceLocker(sdir).lock_and_update_brief([proto_a], brief_path=brief_path, kind="prototype", self_reference=False)
        locked_brief = read_json(brief_path)

        # Mutate live original file AFTER locking (simulating edits made during the session that were NOT reviewed).
        write_text(proto_a, "<h1>Version A2 unreviewed</h1>")

        banked = bank_baseline(sdir, locked_brief, completed=True)
        b_path = banked["baseline_path"]

        # Next session locking A2 must detect source_changed=True because baseline banked locked A1, not live A2!
        sdir_next = self.sb.path("apps", "notes", ".auto-refine", "runs", "s_next")
        os.makedirs(sdir_next, exist_ok=True)
        brief_next_path = os.path.join(sdir_next, "brief.json")
        init_or_update_brief(
            brief_next_path,
            source_kind="prototype",
            source_paths=[proto_a],
            destination_name="Notes",
            project_path=proj,
            destination_target="NotesMac",
            destination_platform="macOS",
            destination_version="27",
        )
        SourceLocker(sdir_next).lock_and_update_brief([proto_a], brief_path=brief_next_path, kind="prototype", self_reference=False)
        scope_a2 = compute_incremental_scope(b_path, read_json(brief_next_path))
        self.assertTrue(
            scope_a2["source_changed"],
            "Baseline must certify locked V1 provenance so unreviewed V2 edits trigger source_changed=True",
        )

        # Switching to a different source selection (proto_b) must ALSO report source_changed=True even if proto_a is reverted!
        write_text(proto_a, "<h1>Version A1</h1>")
        sdir_other = self.sb.path("apps", "notes", ".auto-refine", "runs", "s_other")
        os.makedirs(sdir_other, exist_ok=True)
        brief_other_path = os.path.join(sdir_other, "brief.json")
        init_or_update_brief(
            brief_other_path,
            source_kind="prototype",
            source_paths=[proto_b],
            destination_name="Notes",
            project_path=proj,
            destination_target="NotesMac",
            destination_platform="macOS",
            destination_version="27",
        )
        SourceLocker(sdir_other).lock_and_update_brief([proto_b], brief_path=brief_other_path, kind="prototype", self_reference=False)
        scope_other = compute_incremental_scope(b_path, read_json(brief_other_path))
        self.assertTrue(
            scope_other["source_changed"],
            "Switching source selection to a different prototype must report source_changed=True",
        )

    def test_reordered_html_entrypoints_trigger_source_changed_and_bank_refuses_mismatched_manifest(self) -> None:
        from _autorefine.session import SourceLocker

        proj = self.sb.path("apps", "orderdemo")
        os.makedirs(proj, exist_ok=True)
        proto_a = write_text(self.sb.path("order_protos", "a.html"), "<h1>A</h1>")
        proto_b = write_text(self.sb.path("order_protos", "b.html"), "<h1>B</h1>")

        sdir1 = self.sb.path("apps", "orderdemo", ".auto-refine", "runs", "s1")
        os.makedirs(sdir1, exist_ok=True)
        brief1_path = os.path.join(sdir1, "brief.json")
        init_or_update_brief(
            brief1_path,
            source_kind="prototype",
            source_paths=[proto_a, proto_b],
            destination_name="OrderDemo",
            project_path=proj,
            destination_target="OrderMac",
            destination_platform="macOS",
        )
        SourceLocker(sdir1).lock_and_update_brief(
            [proto_a, proto_b], brief_path=brief1_path, kind="prototype", self_reference=False
        )
        banked = bank_baseline(sdir1, read_json(brief1_path), completed=True)
        b_path = banked["baseline_path"]

        # Reordering [a.html, b.html] -> [b.html, a.html] changes the entry point and MUST report source_changed=True.
        sdir2 = self.sb.path("apps", "orderdemo", ".auto-refine", "runs", "s2")
        os.makedirs(sdir2, exist_ok=True)
        brief2_path = os.path.join(sdir2, "brief.json")
        init_or_update_brief(
            brief2_path,
            source_kind="prototype",
            source_paths=[proto_b, proto_a],
            destination_name="OrderDemo",
            project_path=proj,
            destination_target="OrderMac",
            destination_platform="macOS",
        )
        SourceLocker(sdir2).lock_and_update_brief(
            [proto_b, proto_a], brief_path=brief2_path, kind="prototype", self_reference=False
        )
        scope_reordered = compute_incremental_scope(b_path, read_json(brief2_path))
        self.assertTrue(
            scope_reordered["source_changed"],
            "Reordering [a.html, b.html] -> [b.html, a.html] must report source_changed=True",
        )

        # H-09: bank_baseline must refuse to certify when brief.json and lock_manifest.json disagree on source paths.
        proto_c = write_text(self.sb.path("order_protos", "c.html"), "<h1>C</h1>")
        init_or_update_brief(brief1_path, source_paths=[proto_c])
        with self.assertRaises(ValueError):
            bank_baseline(sdir1, read_json(brief1_path), completed=True)

    def test_zero_behavior_completion_requires_the_baseline_to_remain_complete(self) -> None:
        from _autorefine.session import evaluate_session_completion, record_round_state
        from tests.support.builders import controller_args

        cfg = self.sb.project()
        prototype = write_text(self.sb.path("index.html"), "<h1>Home</h1>")
        args = ("--mode", "rounds", "--rounds", "1", "--source-path", prototype, "--source-kind", "prototype")
        seed = self.sb.bootstrap(cfg, *args, task="seed")
        brief = read_json(seed["brief_path"])
        bank_baseline(seed["session_dir"], brief, completed=True)

        review = self.sb.bootstrap(cfg, *args, task="review")
        state = review["state_path"]
        record_round_state(
            state, controller_args("record-round", "--state", state, "--round-id", "r1", "--status", "pass"),
        )
        self.assertEqual(evaluate_session_completion(review["session_dir"])["completion_status"], "complete")

        bank_baseline(seed["session_dir"], brief, completed=False)
        result = evaluate_session_completion(review["session_dir"])
        self.assertEqual(result["completion_status"], "in_progress")
        self.assertEqual(result["evaluation"]["reason"], "behaviors_not_recorded_yet")

    def test_relocking_reordered_sources_revokes_cached_zero_behavior_completion_exemption(self) -> None:
        from _autorefine.session import SourceLocker, evaluate_session_completion, record_round_state
        from tests.support.builders import controller_args

        cfg = self.sb.project()
        proj = os.path.dirname(os.path.dirname(cfg))
        proto_a = write_text(self.sb.path("relock_protos", "a.html"), "<h1>A</h1>")
        proto_b = write_text(self.sb.path("relock_protos", "b.html"), "<h1>B</h1>")

        boot1 = self.sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_a, "--source-path", proto_b,
            "--source-kind", "prototype", "--instruction", "Build.",
            task="relock-seed",
        )
        bank_baseline(boot1["session_dir"], read_json(boot1["brief_path"]), completed=True)

        # Bootstrap session 2 with identical [a, b] -> gets incremental_zero_behavior_delta=True.
        boot2 = self.sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_a, "--source-path", proto_b,
            "--source-kind", "prototype", "--instruction", "Build.",
            task="relock-check",
        )
        self.assertTrue(read_json(boot2["state_path"]).get("incremental_zero_behavior_delta"))

        # Now re-lock session 2 with reordered [b, a] and finish 1 round with 0 recorded behaviors.
        SourceLocker(boot2["session_dir"]).lock_and_update_brief(
            [proto_b, proto_a], brief_path=boot2["brief_path"], kind="prototype", self_reference=False, force=True
        )
        record_round_state(
            boot2["state_path"],
            controller_args("record-round", "--state", boot2["state_path"], "--round-id", "r1", "--status", "pass"),
        )
        comp = evaluate_session_completion(boot2["session_dir"])
        self.assertNotEqual(
            comp["completion_status"],
            "complete",
            "Re-locking reordered sources left stale incremental_zero_behavior_delta certifying 0 behaviors complete",
        )

    def test_repeated_finalization_after_relock_never_restores_zero_behavior_completion(self) -> None:
        from _autorefine.report import finalize_session
        from _autorefine.session import SourceLocker, record_round_state, resolve_baseline_path
        from tests.support.builders import controller_args

        cfg = self.sb.project()
        proj = os.path.dirname(os.path.dirname(cfg))
        proto_a = write_text(self.sb.path("repeat_fin_protos", "a.html"), "<h1>A</h1>")
        proto_b = write_text(self.sb.path("repeat_fin_protos", "b.html"), "<h1>B</h1>")

        boot1 = self.sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_a, "--source-path", proto_b,
            "--source-kind", "prototype", "--instruction", "Build.",
            task="repeat-fin-seed",
        )
        bank_baseline(boot1["session_dir"], read_json(boot1["brief_path"]), completed=True)

        boot2 = self.sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_a, "--source-path", proto_b,
            "--source-kind", "prototype", "--instruction", "Build.",
            task="repeat-fin-check",
        )
        self.assertTrue(read_json(boot2["state_path"]).get("incremental_zero_behavior_delta"))

        SourceLocker(boot2["session_dir"]).lock_and_update_brief(
            [proto_b, proto_a], brief_path=boot2["brief_path"], kind="prototype", self_reference=False, force=True
        )
        record_round_state(
            boot2["state_path"],
            controller_args("record-round", "--state", boot2["state_path"], "--round-id", "r1", "--status", "pass"),
        )

        fin1 = finalize_session(boot2["state_path"], now=None, serve=False, host="127.0.0.1", port=None)
        self.assertNotEqual(fin1["completion_status"], "complete")

        # Second finalization must NEVER promote 0 recorded behaviors to complete via the incomplete baseline.
        fin2 = finalize_session(boot2["state_path"], now=None, serve=False, host="127.0.0.1", port=None)
        self.assertNotEqual(
            fin2["completion_status"],
            "complete",
            "Repeated finalization restored zero-behavior exemption from an incomplete baseline",
        )
        b_path = boot2["baseline_path"]
        self.assertFalse(read_json(b_path).get("completed"))

    def test_empty_baseline_paths_rejects_new_prototype_zero_behavior_completion_and_requires_qualifying_metadata(self) -> None:
        from _autorefine.report import finalize_session
        from _autorefine.session import evaluate_session_completion, record_round_state
        from tests.support.builders import controller_args

        cfg = self.sb.project()
        proj = os.path.dirname(os.path.dirname(cfg))

        # 1. Completed baseline with empty source paths (e.g., externally supplied evidence).
        s_empty = self.sb.path("apps", "empty_seed")
        os.makedirs(s_empty, exist_ok=True)
        brief_empty = init_or_update_brief(
            os.path.join(s_empty, "brief.json"),
            source_kind="prototype",
            source_paths=[],
            self_reference=False,
            instructions=["Seed baseline."],
            destination_name="Demo",
            project_path=proj,
            destination_target="Demo",
            destination_platform="macOS",
        )
        bank_baseline(s_empty, brief_empty, completed=True)

        # 2. Bootstrapping a new session with a newly supplied local HTML prototype must detect source_changed=True.
        proto_new = write_text(self.sb.path("new_proto", "index.html"), "<h1>Brand new</h1>")
        boot = self.sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto_new,
            "--source-kind", "prototype", "--instruction", "Build new prototype.",
            task="new-proto-after-empty",
        )
        self.assertTrue(boot["incremental_scope"]["source_changed"])
        self.assertFalse(read_json(boot["state_path"]).get("incremental_zero_behavior_delta"))

        record_round_state(
            boot["state_path"],
            controller_args("record-round", "--state", boot["state_path"], "--round-id", "r1", "--status", "pass"),
        )
        fin = finalize_session(boot["state_path"], now=None, serve=False, host="127.0.0.1", port=None)
        self.assertNotEqual(fin["completion_status"], "complete")

        # 3. Legacy state carrying incremental_zero_behavior_delta without qualifying metadata must NOT grant exemption.
        st = read_json(boot["state_path"])
        st["incremental_zero_behavior_delta"] = True
        st.pop("incremental_zero_behavior_qualifying", None)
        from _autorefine.primitives import save_json
        save_json(boot["state_path"], st)
        comp = evaluate_session_completion(boot["session_dir"])
        self.assertNotEqual(comp["completion_status"], "complete")

    def test_source_provenance_caches_git_repo_metadata_and_batches_status_queries(self) -> None:
        from unittest import mock
        from _autorefine import session as session_mod

        repo_dir = self.sb.path("mock_git_repo")
        os.makedirs(repo_dir, exist_ok=True)
        staged = {os.path.join(repo_dir, f"f_{i:02d}.html"): f"sha_{i:02d}" for i in range(25)}
        git_calls: list[list[str]] = []

        def _fake_git_out(cwd: str, args: list[str]) -> str | None:
            git_calls.append(list(args))
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return repo_dir
            if args[:2] == ["rev-parse", "HEAD"]:
                return "abc123def456"
            if args[:3] == ["remote", "get-url", "origin"]:
                return "https://example.invalid/repo.git"
            if args[:2] == ["status", "--porcelain"]:
                return ""
            return None

        with mock.patch.object(session_mod, "_git_out", side_effect=_fake_git_out):
            repos, standalone = session_mod.BaselineStore.collect_source_vcs_snapshot([], staged_hashes=staged)

        self.assertEqual(standalone, [])
        self.assertEqual(len(repos), 1)
        self.assertEqual(len(repos[0]["files"]), 25)
        self.assertLessEqual(
            len(git_calls),
            4,
            f"Expected cached/batched git provenance (<=4 calls for 25 files), saw {len(git_calls)}: {git_calls}",
        )


if __name__ == "__main__":
    unittest.main()
