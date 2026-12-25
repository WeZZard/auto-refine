"""Unit tests for atomic report publication and non-mutating round reconstruction."""

from __future__ import annotations

import copy
import os
import unittest
from unittest import mock

from _autorefine.ledgers import record_defect
from _autorefine.report import build_report
from _autorefine import report as report_builder_mod
from _autorefine.report import ReportBuilder
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json


class ReportAtomicPublicationTests(unittest.TestCase):
    def test_failed_html_or_markdown_render_preserves_existing_report_without_temp_files(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", destination_name="AtomicDemo", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        before_png = sb.png("media_src/before.png", color="red")
        after_png = sb.png("media_src/after.png", color="green")
        record_defect(
            sb.defects_path(sdir),
            defect_id="d1",
            title="Initial defect title",
            category="static",
            severity="high",
            status="fixed",
            round_id="r1",
            node_ids=["s0"],
            edge_ids=["e0"],
            before_frame=before_png,
            after_frame=after_png,
        )

        initial = build_report(session_dir=sdir)
        report_dir = os.path.join(sdir, "report")
        with open(initial["index_html"], "rb") as fh:
            orig_html = fh.read()
        with open(initial["summary_md"], "rb") as fh:
            orig_md = fh.read()
        with open(initial["manifest_json"], "rb") as fh:
            orig_manifest = fh.read()
        media_before_path = os.path.join(os.path.dirname(initial["index_html"]), "media", "e0", "d1", "before.png")
        with open(media_before_path, "rb") as fh:
            orig_media = fh.read()
        self.assertIn(b"Initial defect title", orig_md)

        # Mutate both defect title and source image before triggering rebuild failures so any partial overwrite is detectable.
        sb.png("media_src/before.png", color="blue")
        record_defect(sb.defects_path(sdir), defect_id="d1", title="Updated defect title during failed rebuild")

        # Case 1: template reading fails AFTER media packaging.
        with mock.patch.object(report_builder_mod, "_read_template", side_effect=RuntimeError("template missing")):
            with self.assertRaisesRegex(RuntimeError, "template missing"):
                build_report(session_dir=sdir)

        with open(initial["index_html"], "rb") as fh:
            self.assertEqual(fh.read(), orig_html)
        with open(initial["summary_md"], "rb") as fh:
            self.assertEqual(fh.read(), orig_md)
        with open(initial["manifest_json"], "rb") as fh:
            self.assertEqual(fh.read(), orig_manifest)
        with open(media_before_path, "rb") as fh:
            self.assertEqual(fh.read(), orig_media)
        self.assertFalse([f for f in os.listdir(report_dir) if f.endswith(".tmp")])

        # Case 2: Markdown summary rendering fails after HTML succeeds.
        with mock.patch.object(
            ReportBuilder, "render_summary_markdown", side_effect=RuntimeError("markdown render failed")
        ):
            with self.assertRaisesRegex(RuntimeError, "markdown render failed"):
                build_report(session_dir=sdir)

        with open(initial["index_html"], "rb") as fh:
            self.assertEqual(fh.read(), orig_html)
        with open(initial["summary_md"], "rb") as fh:
            self.assertEqual(fh.read(), orig_md)
        with open(initial["manifest_json"], "rb") as fh:
            self.assertEqual(fh.read(), orig_manifest)
        with open(media_before_path, "rb") as fh:
            self.assertEqual(fh.read(), orig_media)
        self.assertFalse([f for f in os.listdir(report_dir) if f.endswith(".tmp")])

        # Case 3: os.replace fails on current.json commit (must preserve previous generation and clean up new dir).
        real_replace = os.replace
        failed = {"done": False}

        def _fail_current_pointer_replace(src: str, dst: str) -> None:
            if not failed["done"] and os.path.basename(dst) == "current.json":
                failed["done"] = True
                raise OSError("simulated current.json replace failure")
            real_replace(src, dst)

        with mock.patch("os.replace", side_effect=_fail_current_pointer_replace):
            with self.assertRaises(OSError):
                build_report(session_dir=sdir)

        self.assertTrue(failed["done"], "Fault injection must trigger on current.json os.replace commit")

        current_ptr = os.path.join(report_dir, "current.json")
        self.assertTrue(os.path.isfile(current_ptr))
        published = read_json(current_ptr)
        active_html = os.path.join(report_dir, published["index_html"])
        active_md = os.path.join(report_dir, published["summary_md"])
        with open(active_html, "rb") as fh:
            self.assertEqual(fh.read(), orig_html)
        with open(active_md, "rb") as fh:
            self.assertEqual(fh.read(), orig_md)
        self.assertFalse([f for f in os.listdir(report_dir) if f.endswith(".tmp")])

    def test_reconstruct_rounds_does_not_mutate_caller_packaged_paths_in_place(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", destination_name="RoundDemo", destination_platform="macOS")

        packaged_paths = [
            {
                "path_id": "e0",
                "title": "Launch Home",
                "status": "passed",
                "defects": [
                    {
                        "defect_id": "d1",
                        "title": "Header spacing",
                        "category": "static",
                        "status": "fixed",
                        "round_id": "round_01",
                    }
                ],
            }
        ]
        snapshot_before = copy.deepcopy(packaged_paths)
        raw_map = {
            "rounds": [{"round_id": "round_01", "wave": 1, "status": "pass", "path_ids": ["e0"]}],
            "paths": [
                {
                    "path_id": "e0",
                    "defects": [{"defect_id": "d1", "round_id": "round_01"}],
                }
            ],
        }

        enriched_paths, rounds, explicit = ReportBuilder.reconstruct_rounds_and_enrich(sdir, raw_map, packaged_paths)
        self.assertTrue(explicit)
        self.assertEqual(len(rounds), 1)
        self.assertEqual(packaged_paths, snapshot_before)
        self.assertEqual(enriched_paths[0]["defects"][0]["round_index"], 1)
        self.assertEqual(enriched_paths[0]["defects"][0]["round_label"], "Round 1")

    def test_interruption_after_current_json_commit_preserves_committed_generation(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", destination_name="CommitSafe", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))

        from _autorefine import report as report_mod

        real_save_json = report_mod.save_json
        interrupted = {"done": False}

        def _commit_then_interrupt(path: str, payload: object) -> None:
            real_save_json(path, payload)
            if not interrupted["done"] and os.path.basename(path) == "current.json":
                interrupted["done"] = True
                raise KeyboardInterrupt("simulated interrupt right after current.json commit")

        with mock.patch.object(report_mod, "save_json", side_effect=_commit_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                build_report(session_dir=sdir)

        self.assertTrue(interrupted["done"])
        report_dir = os.path.join(sdir, "report")
        current = read_json(os.path.join(report_dir, "current.json"))
        committed_gen_dir = os.path.join(report_dir, current["generation_dir"])
        self.assertTrue(
            os.path.isdir(committed_gen_dir),
            f"Committed generation {committed_gen_dir} was deleted after current.json commit",
        )
        self.assertTrue(os.path.isfile(os.path.join(report_dir, current["index_html"])))

    def test_finalize_session_reconciles_completion_when_defect_added_mid_build(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        config_path = sb.project()
        repo_dir = os.path.dirname(os.path.dirname(config_path))
        proto = os.path.join(repo_dir, "proto.html")
        with open(proto, "w", encoding="utf-8") as fh:
            fh.write("<p>Proto</p>\n")
        boot = sb.bootstrap(
            config_path,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build app.",
            task="mid-finalize",
        )
        sdir = boot["session_dir"]
        state_path = boot["state_path"]
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        src_png = sb.png("src_e1.png", color="green")
        app_png = sb.png("app_e1.png", color="green")
        sb.behavior(sdir, "b1", frames=[src_png], edge_id="e1")
        sb.observation(sdir, "b1", frames=[app_png], then_app="Panel opens.")
        from _autorefine.ledgers import record_behavior_verdict
        from _autorefine.session import record_round_state
        from tests.support.builders import controller_args

        record_behavior_verdict(
            os.path.join(sdir, "behaviors.json"),
            behavior_id="b1",
            status="implemented",
            judges=[
                {"judge": "judge_1", "verdict": "implemented"},
                {"judge": "judge_2", "verdict": "implemented"},
            ],
            _internal_verified_reconcile=True,
        )
        record_round_state(
            state_path,
            controller_args("record-round", "--state", state_path, "--round-id", "r1", "--status", "pass"),
        )
        from _autorefine import report as report_mod
        from _autorefine.ledgers import record_defect

        real_build = report_mod.build_report
        injected = {"done": False}

        def _build_with_concurrent_defect(*args: object, **kwargs: object) -> dict[str, object]:
            out = real_build(*args, **kwargs)
            if not injected["done"]:
                injected["done"] = True
                record_defect(
                    os.path.join(sdir, "defects.json"),
                    defect_id="late_defect",
                    title="Late open defect introduced during finalization",
                    category="static",
                    severity="high",
                    status="open",
                    node_ids=["s1"],
                )
            return out

        with mock.patch.object(report_mod, "build_report", side_effect=_build_with_concurrent_defect):
            summary = report_mod.finalize_session(state_path, now=None, serve=False, host="127.0.0.1", port=None)

        self.assertTrue(injected["done"])
        self.assertEqual(summary["completion_status"], "in_progress")
        persisted_state = read_json(state_path)
        self.assertEqual(persisted_state["final_completion_status"], "in_progress")


if __name__ == "__main__":
    unittest.main()
