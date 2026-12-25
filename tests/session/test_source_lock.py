"""Unit tests for atomic multi-path source locking, HTML asset discovery, and symlink boundaries."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from _autorefine import session as session_intake
from _autorefine.session import lock_source_artifact

from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text, write_bytes, write_text


class SourceLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = make_temp_dir(self)
        self.builder = SessionBuilder(self.tmp)

    def _build_html_prototype_with_assets(self, folder_name: str = "proto") -> tuple[str, str]:
        proto_dir = self.builder.path(folder_name)
        write_text(os.path.join(proto_dir, "bundle.js"), "window.READY = 1;")
        write_text(os.path.join(proto_dir, "icon.svg"), "<svg></svg>")
        write_bytes(os.path.join(proto_dir, "hero 2x.png"), b"\x89PNG\r\n\x1a\n")
        write_bytes(os.path.join(proto_dir, "fonts", "ui.woff2"), b"WOFF2")
        write_text(os.path.join(proto_dir, ".build", "gen.js"), "1;")
        write_text(os.path.join(proto_dir, "styles.css"), '@font-face { src: url("fonts/ui.woff2?v=2"); }')
        html_file = write_text(
            os.path.join(proto_dir, "index.html"),
            '<link rel="stylesheet" href="styles.css?v=9">'
            '<script src="bundle.js?v=1"></script>'
            '<script src=".build/gen.js"></script>'
            '<img src="icon.svg#mark" srcset="hero%202x.png 2x">',
        )
        return proto_dir, html_file

    def test_failed_relock_keeps_existing_evidence(self) -> None:
        config_path = self.builder.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        good_html = write_text(os.path.join(repo_dir, "good.html"), "<p>Good</p>")
        boot = self.builder.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "2",
            "--source-path", good_html, "--source-kind", "prototype",
            "--instruction", "Build.",
        )
        session_dir = boot["session_dir"]
        env_file = write_text(os.path.join(session_dir, "source", "environment.json"), "{}")

        with self.assertRaises(FileNotFoundError):
            lock_source_artifact(
                session_dir=session_dir,
                source_path=os.path.join(repo_dir, "missing.html"),
            )

        self.assertTrue(os.path.isfile(env_file))
        initial_entry = read_json(boot["brief_path"])["source"]["entry_path"]
        self.assertEqual(read_text(initial_entry), "<p>Good</p>")

    def test_reference_product_is_copied_and_hashed_by_content(self) -> None:
        source_app = self.builder.path("RefApp.app")
        plist_path = write_text(os.path.join(source_app, "Info.plist"), "v1")
        fixed_commit = "a" * 40

        first_lock = lock_source_artifact(
            session_dir=self.builder.path("session_one"),
            source_path=source_app,
            kind="product",
            git_commit=fixed_commit,
        )
        self.assertNotEqual(first_lock["locked_path"], os.path.abspath(source_app))

        write_text(plist_path, "v2-uncommitted")
        self.assertEqual(read_text(os.path.join(first_lock["locked_path"], "Info.plist")), "v1")

        second_lock = lock_source_artifact(
            session_dir=self.builder.path("session_two"),
            source_path=source_app,
            kind="product",
            git_commit=fixed_commit,
        )
        self.assertNotEqual(first_lock["sha256"], second_lock["sha256"])

    def test_html_lock_copies_referenced_assets_and_multiple_paths(self) -> None:
        proto_dir, html_file = self._build_html_prototype_with_assets()
        mock_file = write_text(os.path.join(proto_dir, "mock.json"), '{"devices":[]}')
        lock_meta = lock_source_artifact(
            session_dir=self.builder.path("session"),
            source_path=[html_file, mock_file],
            kind="prototype",
        )
        snapshot_dir = lock_meta["locked_path"]
        for rel_path in (
            "index.html",
            "mock.json",
            "bundle.js",
            "icon.svg",
            "hero 2x.png",
            "styles.css",
            "fonts/ui.woff2",
            ".build/gen.js",
        ):
            self.assertTrue(
                os.path.isfile(os.path.join(snapshot_dir, rel_path)),
                f"Missing locked asset: {rel_path}",
            )

    def test_html_lock_hashes_every_copied_asset(self) -> None:
        proto_dir, html_file = self._build_html_prototype_with_assets()
        first_lock = lock_source_artifact(
            session_dir=self.builder.path("session_one"),
            source_path=html_file,
            kind="prototype",
        )
        write_text(os.path.join(proto_dir, ".build", "gen.js"), "2;")
        second_lock = lock_source_artifact(
            session_dir=self.builder.path("session_two"),
            source_path=html_file,
            kind="prototype",
        )
        self.assertNotEqual(first_lock["sha256"], second_lock["sha256"])

    def test_symlink_outside_prototype_is_rejected(self) -> None:
        proto_dir = self.builder.path("proto")
        os.makedirs(proto_dir)
        secret_file = write_text(self.builder.path("secret.js"), "SECRET")
        os.symlink(secret_file, os.path.join(proto_dir, "leak.js"))
        html_file = write_text(os.path.join(proto_dir, "index.html"), '<script src="leak.js"></script>')

        with self.assertRaises(ValueError):
            lock_source_artifact(
                session_dir=self.builder.path("session"),
                source_path=html_file,
            )

    def test_manifest_save_failure_restores_previous_snapshot_version(self) -> None:
        proto_file = write_text(self.builder.path("proto", "index.html"), "<p>Version 1</p>")
        session_dir = self.builder.path("session_tx")
        first_lock = lock_source_artifact(session_dir=session_dir, source_path=proto_file, kind="prototype")
        manifest_path = os.path.join(session_dir, "source", "lock_manifest.json")

        write_text(proto_file, "<p>Version 2</p>")
        real_save_json = session_intake.save_json

        def _fail_on_manifest(path: str, payload: dict[str, object]) -> None:
            if os.path.abspath(path) == os.path.abspath(manifest_path):
                raise OSError("simulated disk full on manifest write")
            real_save_json(path, payload)

        with mock.patch.object(session_intake, "save_json", side_effect=_fail_on_manifest):
            with self.assertRaises(OSError):
                lock_source_artifact(session_dir=session_dir, source_path=proto_file, kind="prototype", force=True)

        self.assertEqual(read_text(first_lock["entry_path"]), "<p>Version 1</p>")
        self.assertEqual(read_json(manifest_path)["sha256"], first_lock["sha256"])
        leftovers = [
            name for name in os.listdir(os.path.join(session_dir, "source"))
            if name.startswith((".snapshot_old_", ".snapshot_stage_"))
        ]
        self.assertEqual(leftovers, [])

    def test_identical_digest_relock_verifies_snapshot_integrity_and_rebuilds_if_missing(self) -> None:
        proto_file = write_text(self.builder.path("proto_recover", "index.html"), "<p>Recoverable</p>")
        session_dir = self.builder.path("session_recover")
        first_lock = lock_source_artifact(session_dir=session_dir, source_path=proto_file, kind="prototype")
        self.assertIn(os.path.join("source", "snapshots"), first_lock["locked_path"])

        # Corrupt/delete the referenced snapshot directory while lock_manifest.json still claims it exists.
        import shutil
        shutil.rmtree(first_lock["locked_path"])
        self.assertFalse(os.path.exists(first_lock["locked_path"]))

        relocked = lock_source_artifact(session_dir=session_dir, source_path=proto_file, kind="prototype")
        self.assertTrue(os.path.isfile(relocked["entry_path"]))
        self.assertEqual(read_text(relocked["entry_path"]), "<p>Recoverable</p>")
        self.assertEqual(relocked["sha256"], first_lock["sha256"])

    def test_force_relock_reuses_intact_snapshot_and_retains_previous_snapshots(self) -> None:
        proto_file = write_text(self.builder.path("proto_force", "index.html"), "<p>V1</p>")
        session_dir = self.builder.path("session_force")
        first_lock = lock_source_artifact(session_dir=session_dir, source_path=proto_file, kind="prototype")
        v1_dir = first_lock["locked_path"]
        v1_inode = os.stat(v1_dir).st_ino

        # Identical content with --force must reuse the intact content-addressed directory without moving it aside.
        forced_same = lock_source_artifact(
            session_dir=session_dir, source_path=proto_file, kind="prototype", force=True
        )
        self.assertEqual(forced_same["locked_path"], v1_dir)
        self.assertEqual(os.stat(v1_dir).st_ino, v1_inode)

        # Updating to V2 with --force must publish V2 at a new path while retaining V1 for active readers.
        write_text(proto_file, "<p>V2</p>")
        v2_lock = lock_source_artifact(
            session_dir=session_dir, source_path=proto_file, kind="prototype", force=True
        )
        self.assertNotEqual(v2_lock["locked_path"], v1_dir)
        self.assertTrue(os.path.isdir(v2_lock["locked_path"]))
        self.assertTrue(os.path.isdir(v1_dir), "Previous snapshot directory must be retained on force relock")
        self.assertEqual(read_text(first_lock["entry_path"]), "<p>V1</p>")
        self.assertEqual(read_text(v2_lock["entry_path"]), "<p>V2</p>")

    def test_html_lock_hashes_staged_node_modules_asset_and_updates_entry_on_reorder(self) -> None:
        proto_dir = self.builder.path("proto_nm")
        nm_js = write_text(os.path.join(proto_dir, "node_modules", "widget.js"), "window.W = 1;")
        html_a = write_text(os.path.join(proto_dir, "a.html"), '<script src="node_modules/widget.js"></script>')
        html_b = write_text(os.path.join(proto_dir, "b.html"), "<p>B</p>")

        lock_1 = lock_source_artifact(session_dir=self.builder.path("s_nm_1"), source_path=[html_a, html_b], kind="prototype")
        self.assertTrue(os.path.isfile(os.path.join(lock_1["locked_path"], "node_modules", "widget.js")))

        # Modifying the referenced node_modules asset must change the snapshot digest.
        write_text(nm_js, "window.W = 2;")
        lock_2 = lock_source_artifact(session_dir=self.builder.path("s_nm_2"), source_path=[html_a, html_b], kind="prototype")
        self.assertNotEqual(lock_1["sha256"], lock_2["sha256"])

        # Reordering identical files must update entry_path even when content digest matches.
        reordered = lock_source_artifact(
            session_dir=self.builder.path("s_nm_2"), source_path=[html_b, html_a], kind="prototype"
        )
        self.assertTrue(reordered["entry_path"].endswith("/b.html"), f"Expected b.html entry, got {reordered['entry_path']}")

    def test_lock_and_update_brief_preserves_urls_syncs_self_reference_and_clears_stale_capabilities(self) -> None:
        from _autorefine.session import SourceLocker, init_or_update_brief

        # Case 1: mixed local + URL prototype retains declared remote URLs when local paths are locked.
        sdir_mix = self.builder.path("session_urls")
        brief_mix = os.path.join(sdir_mix, "brief.json")
        local_html = write_text(self.builder.path("proto_u", "index.html"), "<p>Local</p>")
        remote_url = "https://example.com/prototype"
        init_or_update_brief(
            brief_mix,
            source_kind="prototype",
            source_paths=[local_html, remote_url],
            destination_name="Demo",
            destination_platform="macOS",
        )
        SourceLocker(sdir_mix).lock_and_update_brief(
            [local_html], brief_path=brief_mix, kind="prototype", self_reference=False
        )
        updated_mix = read_json(brief_mix)
        self.assertIn(remote_url, updated_mix["source"].get("paths") or [])
        self.assertIn(os.path.abspath(local_html), updated_mix["source"].get("paths") or [])

        # Case 2: switching a product self_reference session to a prototype clears self_reference and stale capabilities.
        sdir_sw = self.builder.path("session_switch")
        brief_sw = os.path.join(sdir_sw, "brief.json")
        init_or_update_brief(
            brief_sw,
            source_kind="product",
            self_reference=True,
            destination_name="Demo",
            destination_platform="macOS",
        )
        brief = read_json(brief_sw)
        brief["capabilities"] = {"ready": True, "verified": True}
        session_intake.save_json(brief_sw, brief)

        SourceLocker(sdir_sw).lock_and_update_brief(
            [local_html], brief_path=brief_sw, kind="prototype", self_reference=False
        )
        updated_sw = read_json(brief_sw)
        self.assertFalse(updated_sw["source"].get("self_reference"))
        self.assertIsNone(updated_sw.get("capabilities"), "Changing effective source mode must invalidate stale capabilities")

    def test_capability_check_command_does_not_clobber_concurrent_source_lock(self) -> None:
        from _autorefine.session import SourceLocker, _brief_cmd_check_capabilities, init_or_update_brief
        import argparse

        sdir = self.builder.path("session_cap_race")
        brief_path = os.path.join(sdir, "brief.json")
        proto_v1 = write_text(self.builder.path("cap_proto", "index.html"), "<p>V1</p>")
        init_or_update_brief(
            brief_path,
            source_kind="prototype",
            source_paths=[proto_v1],
            self_reference=False,
            destination_name="Demo",
            project_path=self.tmp,
            destination_platform="macOS",
        )
        locked_during_doctor = {"meta": None}

        def _slow_doctor(*args: object, **kwargs: object) -> dict[str, object]:
            locked_during_doctor["meta"] = SourceLocker(sdir).lock_and_update_brief(
                [proto_v1], brief_path=brief_path, kind="prototype", self_reference=False
            )
            return {"ready": True, "verified": False, "preliminary": True}

        args = argparse.Namespace(
            session_dir=sdir, brief=brief_path, workspace_dir=self.tmp,
            skip_live_doctor=True, source_driver="web", destination_driver="macos",
        )
        with mock.patch.object(session_intake, "check_session_capabilities", side_effect=_slow_doctor):
            rc = _brief_cmd_check_capabilities(args)
        self.assertEqual(rc, 0)
        final_brief = read_json(brief_path)
        self.assertIsNotNone(locked_during_doctor["meta"])
        self.assertEqual(
            final_brief["source"].get("sha256"),
            locked_during_doctor["meta"]["sha256"],
            "Capability check clobbered concurrent source lock update in brief.json",
        )

    def test_brief_source_change_clears_lock_metadata_and_cli_lock_handles_mixed_urls_and_capability_signatures(self) -> None:
        import argparse
        from _autorefine.session import SourceLocker, _brief_cmd_lock_source, init_or_update_brief

        sdir = self.builder.path("session_src_sync")
        brief_path = os.path.join(sdir, "brief.json")
        proto_a = write_text(self.builder.path("proto_sync", "a.html"), "<p>A</p>")
        proto_c = write_text(self.builder.path("proto_sync", "c.html"), "<p>C</p>")

        # 1. H-09: changing source_paths from A to C must clear stale locked_path/entry_path/sha256 in brief.json.
        init_or_update_brief(
            brief_path,
            source_kind="prototype",
            source_paths=[proto_a],
            destination_name="Demo",
            project_path=self.tmp,
            destination_platform="macOS",
        )
        SourceLocker(sdir).lock_and_update_brief([proto_a], brief_path=brief_path, kind="prototype", self_reference=False)
        self.assertIsNotNone(read_json(brief_path)["source"].get("sha256"))

        init_or_update_brief(brief_path, source_paths=[proto_c])
        brief_after_switch = read_json(brief_path)
        self.assertIsNone(
            brief_after_switch["source"].get("sha256"),
            "Changing source_paths kept stale sha256 from previous source",
        )
        self.assertIsNone(brief_after_switch["source"].get("locked_path"))

        # 2. M-09: `session lock-source` CLI with mixed local + remote URL in brief.json must succeed and keep URL.
        sdir_mix = self.builder.path("session_cli_mix")
        brief_mix = os.path.join(sdir_mix, "brief.json")
        remote_url = "https://example.com/live-proto"
        init_or_update_brief(
            brief_mix,
            source_kind="prototype",
            source_paths=[proto_a, remote_url],
            destination_name="Demo",
            project_path=self.tmp,
            destination_platform="macOS",
        )
        rc = _brief_cmd_lock_source(
            argparse.Namespace(
                session_dir=sdir_mix, source_path=[], kind=None,
                self_reference=False, git_commit=None, force=False,
            )
        )
        self.assertEqual(rc, 0)
        mixed_after = read_json(brief_mix)
        self.assertIn(remote_url, mixed_after["source"].get("paths") or [])
        self.assertIsNotNone(mixed_after["source"].get("sha256"))

        # 3. M-10: updating only instructions on a locked prototype must NOT clear capabilities,
        #    while changing destination.project_path MUST clear capabilities.
        mixed_after["capabilities"] = {"ready": True, "verified": True}
        session_intake.save_json(brief_mix, mixed_after)
        init_or_update_brief(brief_mix, instructions=["Add another polish instruction."])
        self.assertIsNotNone(
            read_json(brief_mix).get("capabilities"),
            "Instruction-only update unexpectedly invalidated capabilities on locked prototype",
        )
        other_proj = self.builder.path("other_project_root")
        os.makedirs(other_proj, exist_ok=True)
        init_or_update_brief(brief_mix, project_path=other_proj)
        self.assertIsNone(
            read_json(brief_mix).get("capabilities"),
            "Changing destination.project_path failed to invalidate capabilities",
        )

    def test_source_lock_deduplicates_paths_keeps_explicit_urls_uses_staged_membership_and_guards_probe_authority(self) -> None:
        import argparse
        from _autorefine.session import (
            BaselineStore,
            SourceLocker,
            _brief_cmd_check_capabilities,
            _brief_cmd_lock_source,
            bank_baseline,
            init_or_update_brief,
        )

        # 1. NEW-03: duplicate path variants in lock_and_update_brief must deduplicate identically in manifest & brief so bank succeeds.
        proj = self.builder.path("dedup_proj")
        os.makedirs(proj, exist_ok=True)
        sdir_dup = self.builder.path("dedup_proj", ".auto-refine", "runs", "s_dup")
        os.makedirs(sdir_dup, exist_ok=True)
        brief_dup = os.path.join(sdir_dup, "brief.json")
        proto_idx = write_text(self.builder.path("dedup_proto", "index.html"), "<p>Idx</p>")
        proto_dup_variant = os.path.join(os.path.dirname(proto_idx), ".", "index.html")
        init_or_update_brief(
            brief_dup, source_kind="prototype", source_paths=[proto_idx],
            destination_name="Dedup", project_path=proj, destination_target="DedupMac", destination_platform="macOS",
        )
        SourceLocker(sdir_dup).lock_and_update_brief(
            [proto_idx, proto_dup_variant], brief_path=brief_dup, kind="prototype", self_reference=False
        )
        banked = bank_baseline(sdir_dup, read_json(brief_dup), completed=True)
        self.assertTrue(banked["completed"])

        # 2. M-09: explicit new remote URL passed to `session lock-source` on local-only brief must be preserved.
        new_url = "https://example.org/new-explicit-ref"
        rc_url = _brief_cmd_lock_source(
            argparse.Namespace(
                session_dir=sdir_dup, source_path=[proto_idx, new_url], kind=None,
                self_reference=False, git_commit=None, force=True,
            )
        )
        self.assertEqual(rc_url, 0)
        self.assertIn(new_url, read_json(brief_dup)["source"].get("paths") or [])

        # 3. H-09: switching source_paths clears/invalidates lock_manifest.json, and corrupt/mismatched manifest fails banking.
        proto_other = write_text(self.builder.path("dedup_proto", "other.html"), "<p>Other</p>")
        init_or_update_brief(brief_dup, source_paths=[proto_other])
        lock_manifest_path = os.path.join(sdir_dup, "source", "lock_manifest.json")
        self.assertFalse(
            os.path.isfile(lock_manifest_path) and not read_json(lock_manifest_path).get("invalidated"),
            "Switching source_paths left stale active lock_manifest.json on disk",
        )
        write_text(lock_manifest_path, "{corrupt json")
        with self.assertRaises(ValueError):
            bank_baseline(sdir_dup, read_json(brief_dup), completed=True)

        # 4. M-11: provenance enumeration must come from staged tree, not live directory mutated after staging.
        sdir_stage = self.builder.path("session_stage_mem")
        live_dir = self.builder.path("live_proto_dir")
        file_a = write_text(os.path.join(live_dir, "a.html"), "<p>A</p>")
        real_stage = SourceLocker._stage_paths_into
        mutated_live = {"done": False}

        def _swap_live_dir_after_stage(self_locker: SourceLocker, abs_paths: list[str], tmp_snap: str):
            res = real_stage(self_locker, abs_paths, tmp_snap)
            if not mutated_live["done"]:
                mutated_live["done"] = True
                os.unlink(file_a)
                write_text(os.path.join(live_dir, "b.html"), "<p>B</p>")
            return res

        with mock.patch.object(SourceLocker, "_stage_paths_into", autospec=True, side_effect=_swap_live_dir_after_stage):
            meta = SourceLocker(sdir_stage).lock(live_dir, kind="prototype")
        recorded_names = [os.path.basename(e["path"]) for e in (meta.get("vcs_standalone_files") or [])]
        self.assertEqual(recorded_names, ["a.html"], f"Provenance enumerated live dir instead of staged snapshot: {recorded_names}")

        # 5. Late preliminary capability probe must NOT overwrite an authoritative live doctor failure
        #    (realistic failed live doctor has ready=False, verified=False, preliminary=False).
        sdir_cap = self.builder.path("session_cap_auth")
        brief_cap = os.path.join(sdir_cap, "brief.json")
        init_or_update_brief(
            brief_cap, source_kind="prototype", source_paths=[proto_idx],
            destination_name="CapAuth", project_path=proj, destination_platform="macOS",
        )

        def _slow_prelim(*_a: object, **_kw: object) -> dict[str, object]:
            # Meanwhile a real failed live doctor finishes with ready=False, verified=False, preliminary=False.
            cur = read_json(brief_cap)
            cur["capabilities"] = {
                "ready": False, "verified": False, "preliminary": False,
                "checked_at": "2099-01-01T00:00:00Z", "reasons": ["live doctor failed"],
            }
            session_intake.save_json(brief_cap, cur)
            return {"ready": True, "verified": False, "preliminary": True, "checked_at": "2026-01-01T00:00:00Z"}

        with mock.patch.object(session_intake, "check_session_capabilities", side_effect=_slow_prelim):
            rc_cap = _brief_cmd_check_capabilities(
                argparse.Namespace(
                    session_dir=sdir_cap, brief=brief_cap, workspace_dir=proj,
                    skip_live_doctor=True, source_driver="web", destination_driver="macos",
                )
            )
        self.assertEqual(rc_cap, 2)
        self.assertFalse(
            read_json(brief_cap)["capabilities"]["ready"],
            "Late preliminary capability check overwrote realistic failed live doctor (ready=False, verified=False, preliminary=False)",
        )

    def test_source_selection_faults_entry_path_validation_no_brief_urls_and_staged_provenance(self) -> None:
        import argparse
        from unittest import mock
        from _autorefine import primitives, session as session_mod
        from _autorefine.session import (
            BaselineStore,
            SourceLocker,
            _brief_cmd_lock_source,
            bank_baseline,
            init_or_update_brief,
        )

        proj = self.builder.path("proj_h9_m9_m11")
        os.makedirs(proj, exist_ok=True)
        proto_a = write_text(self.builder.path("protos_h9", "a.html"), "<h1>A</h1>")
        proto_b = write_text(self.builder.path("protos_h9", "b.html"), "<h1>B</h1>")

        # 1. Failing lock_manifest.json invalidation during init_or_update_brief must NOT leave brief=B and manifest=A.
        sdir_inv = self.builder.path("s_inv_fail")
        brief_inv = os.path.join(sdir_inv, "brief.json")
        init_or_update_brief(
            brief_inv, source_kind="prototype", source_paths=[proto_a],
            destination_name="InvApp", project_path=proj, destination_platform="macOS",
        )
        SourceLocker(sdir_inv).lock_and_update_brief([proto_a], brief_path=brief_inv, kind="prototype")
        lock_inv = os.path.join(sdir_inv, "source", "lock_manifest.json")
        real_save_json = session_mod.save_json

        def _fail_lock_invalidation(path: str, payload: object) -> None:
            if os.path.abspath(path) == os.path.abspath(lock_inv):
                raise OSError("simulated invalidation I/O failure")
            real_save_json(path, payload)

        with mock.patch.object(session_mod, "save_json", side_effect=_fail_lock_invalidation):
            with self.assertRaises(OSError):
                init_or_update_brief(brief_inv, source_paths=[proto_b])
        # brief.json must still select proto_a (no contradictory brief=B / lock=A state).
        self.assertEqual(read_json(brief_inv)["source"]["paths"], [os.path.abspath(proto_a)])

        # 2. Forced relock where brief.json replacement succeeds but post-replace fsync_dir fails
        #    must NOT roll back lock_manifest.json to proto_a while brief.json stays on proto_b.
        sdir_fs = self.builder.path("s_fsync_fail")
        brief_fs = os.path.join(sdir_fs, "brief.json")
        init_or_update_brief(
            brief_fs, source_kind="prototype", source_paths=[proto_a],
            destination_name="FsApp", project_path=proj, destination_platform="macOS",
        )
        SourceLocker(sdir_fs).lock_and_update_brief([proto_a], brief_path=brief_fs, kind="prototype")
        real_fsync_dir = primitives.fsync_dir
        fsync_failed = {"done": False}

        def _fail_fsync_on_brief_save(dir_path: str) -> None:
            if (
                not fsync_failed["done"]
                and os.path.abspath(dir_path) == os.path.abspath(sdir_fs)
                and read_json(brief_fs)["source"]["paths"] == [os.path.abspath(proto_b)]
            ):
                fsync_failed["done"] = True
                raise OSError("simulated post-replace fsync_dir failure")
            real_fsync_dir(dir_path)

        with mock.patch.object(primitives, "fsync_dir", side_effect=_fail_fsync_on_brief_save):
            with self.assertRaises(OSError):
                SourceLocker(sdir_fs).lock_and_update_brief([proto_b], brief_path=brief_fs, kind="prototype", force=True)
        self.assertTrue(fsync_failed["done"])
        brief_after = read_json(brief_fs)
        lock_after = read_json(os.path.join(sdir_fs, "source", "lock_manifest.json"))
        self.assertEqual(
            brief_after["source"]["sha256"],
            lock_after["sha256"],
            "Post-replace fsync failure rolled back lock_manifest.json while committed brief.json pointed to the new source",
        )

        # 3. Contradictory entry_path in lock_manifest.json (matching sha256 & entry_rel) must be rejected by bank_baseline.
        sdir_ep = self.builder.path("s_bad_entry_path")
        brief_ep = os.path.join(sdir_ep, "brief.json")
        init_or_update_brief(
            brief_ep, source_kind="prototype", source_paths=[proto_a],
            destination_name="EpApp", project_path=proj, destination_platform="macOS",
        )
        SourceLocker(sdir_ep).lock_and_update_brief([proto_a], brief_path=brief_ep, kind="prototype")
        lm_ep = os.path.join(sdir_ep, "source", "lock_manifest.json")
        lm_data = read_json(lm_ep)
        lm_data["entry_path"] = proto_b
        session_mod.save_json(lm_ep, lm_data)
        with self.assertRaises(ValueError):
            bank_baseline(sdir_ep, read_json(brief_ep), completed=True)

        # 4. lock-source CLI without an existing brief.json must preserve explicit remote URLs in both manifests.
        sdir_url = self.builder.path("s_no_brief_url")
        os.makedirs(sdir_url, exist_ok=True)
        rc_url = _brief_cmd_lock_source(
            argparse.Namespace(
                session_dir=sdir_url,
                source_path=[proto_a, "https://example.org/ref"],
                kind="prototype",
                self_reference=False,
                git_commit=None,
                force=False,
            )
        )
        self.assertEqual(rc_url, 0)
        lm_url = read_json(os.path.join(sdir_url, "source", "lock_manifest.json"))
        man_url = read_json(os.path.join(sdir_url, "manifest.json"))
        self.assertIn("https://example.org/ref", lm_url.get("remote_urls") or [])
        self.assertIn("https://example.org/ref", man_url.get("source_urls") or [])

        # 5. Staged provenance must survive live file deletion AND include auto-staged HTML dependencies (style.css).
        html_dir = self.builder.path("html_with_css")
        css_file = write_text(os.path.join(html_dir, "style.css"), "body { color: red; }\n")
        idx_file = write_text(os.path.join(html_dir, "index.html"), '<link rel="stylesheet" href="style.css"><p>Hi</p>')
        sdir_css = self.builder.path("s_html_css")
        meta_css = SourceLocker(sdir_css).lock(idx_file, kind="prototype")
        prov_names = sorted(os.path.basename(e["path"]) for e in (meta_css.get("vcs_standalone_files") or []))
        self.assertEqual(prov_names, ["index.html", "style.css"], f"Auto-staged HTML CSS dependency omitted from provenance: {prov_names}")

        ephemeral_src = write_text(self.builder.path("ephemeral_src", "gone.html"), "<p>Gone</p>")
        sdir_gone = self.builder.path("s_live_deleted")
        real_stage = SourceLocker._stage_paths_into

        def _delete_live_after_stage(self_locker: SourceLocker, abs_paths: list[str], tmp_snap: str):
            res = real_stage(self_locker, abs_paths, tmp_snap)
            if os.path.exists(ephemeral_src):
                os.unlink(ephemeral_src)
            return res

        with mock.patch.object(SourceLocker, "_stage_paths_into", autospec=True, side_effect=_delete_live_after_stage):
            meta_gone = SourceLocker(sdir_gone).lock(ephemeral_src, kind="prototype")
        gone_names = [os.path.basename(e["path"]) for e in (meta_gone.get("vcs_standalone_files") or [])]
        self.assertEqual(gone_names, ["gone.html"], f"Deleted live source dropped staged provenance: {gone_names}")


if __name__ == "__main__":
    unittest.main()
