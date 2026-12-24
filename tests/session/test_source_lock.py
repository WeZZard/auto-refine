"""Unit tests for atomic multi-path source locking, HTML asset discovery, and symlink boundaries."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from _autorefine.session import intake as session_intake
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


if __name__ == "__main__":
    unittest.main()
