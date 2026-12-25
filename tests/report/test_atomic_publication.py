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

    def test_html_title_cannot_hijack_placeholders_and_generation_pruning_bounds_disk_usage(self) -> None:
        from _autorefine import report as report_mod

        html_doc = report_mod.render_offline_html(
            {
                "session_id": "xss-tpl",
                "app_name": "Evil {{PAYLOAD_JSON}} /*__REPORT_JS__*/",
                "platform": "macOS",
                "root_screen": "entry",
                "screens": [],
                "paths": [],
                "rounds": [],
                "stats": {"screens_total": 0, "paths_total": 0, "paths_passed": 0, "defects_total": 0, "defects_fixed": 0},
            }
        )
        self.assertNotIn("const MODEL = {{PAYLOAD_JSON}};", html_doc)
        self.assertIn("const MODEL = {", html_doc)
        self.assertIn("computeDagreLayout", html_doc)

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("prune_gens", destination_name="PruneApp", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        for _ in range(4):
            build_report(session_dir=sdir)
        gens_dir = os.path.join(sdir, "report", "generations")
        remaining = [d for d in os.listdir(gens_dir) if d.startswith("gen-")]
        self.assertLessEqual(len(remaining), 2, f"Expected old generations to be pruned, found {remaining}")

    def test_finalize_session_freezes_clock_preflights_baseline_and_preserves_state_on_error(self) -> None:
        import datetime as dt
        from _autorefine import report as report_mod, session as session_mod
        from _autorefine.exploration_map import init_exploration_map, upsert_edge, upsert_node
        from _autorefine.ledgers import record_behavior_verdict
        from _autorefine.session import record_round_state, resolve_baseline_path
        from tests.support.builders import controller_args

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        repo_dir = os.path.dirname(os.path.dirname(cfg))
        proto = os.path.join(repo_dir, "proto_fin.html")
        with open(proto, "w", encoding="utf-8") as fh:
            fh.write("<p>Proto</p>\n")

        boot = sb.bootstrap(
            cfg,
            "--mode", "until", "--until", "2026-12-25T10:00:00Z", "--now", "2026-12-25T09:00:00Z",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build.",
            task="fin-verify",
        )
        sdir = boot["session_dir"]
        state_path = boot["state_path"]
        shared_img = sb.png("shared_frame.png", color="green")
        map_path = os.path.join(sdir, "exploration_map.json")
        init_exploration_map(map_path)
        upsert_node(map_path, node_id="s0", screen="home")
        upsert_edge(
            map_path, edge_id="e0", kind="launch", from_node="entry", to_node="s0",
            behavior_ids=["b1"], status="passed",
            initial_capture=shared_img, final_capture=shared_img,
        )
        sb.behavior(sdir, "b1", frames=[shared_img], edge_id="e0")
        sb.observation(sdir, "b1", frames=[shared_img], then_app="Works.")
        record_behavior_verdict(
            os.path.join(sdir, "behaviors.json"),
            behavior_id="b1", status="implemented",
            judges=[{"judge": "judge_1", "verdict": "implemented"}, {"judge": "judge_2", "verdict": "implemented"}],
            _internal_verified_reconcile=True,
        )
        record_round_state(
            state_path, controller_args("record-round", "--state", state_path, "--round-id", "r1", "--status", "pass")
        )

        # 1. Baseline preflight failure (invalidated lock_manifest.json) must clean up staged generation and not finalize.
        pre_report = build_report(session_dir=sdir)
        b_path = resolve_baseline_path(repo_dir, "TestApp", "macOS")
        if os.path.exists(b_path):
            os.unlink(b_path)
        current_json = os.path.join(sdir, "report", "current.json")
        lock_manifest_path = os.path.join(sdir, "source", "lock_manifest.json")
        with open(lock_manifest_path, "rb") as fh:
            saved_lock_bytes = fh.read()
        try:
            report_mod.save_json(lock_manifest_path, {"invalidated": True, "reason": "test"})
            with self.assertRaises(ValueError):
                report_mod.finalize_session(state_path, now="2026-12-25T10:30:00Z", serve=False, host="127.0.0.1", port=None)
            self.assertNotIn("finalized_at", read_json(state_path))
            self.assertEqual(read_json(current_json)["generation_id"], pre_report["generation_id"])
            self.assertFalse(os.path.exists(b_path))
        finally:
            with open(lock_manifest_path, "wb") as fh:
                fh.write(saved_lock_bytes)

        # 2. Failure committing current.json must NOT leave state.json finalized or baseline written.
        real_save_json = report_mod.save_json

        def _fail_current_save(path: str, payload: object) -> None:
            if os.path.abspath(path) == os.path.abspath(current_json):
                raise OSError("simulated current.json failure")
            real_save_json(path, payload)

        with mock.patch.object(report_mod, "save_json", side_effect=_fail_current_save):
            with self.assertRaises(OSError):
                report_mod.finalize_session(state_path, now="2026-12-25T10:30:00Z", serve=False, host="127.0.0.1", port=None)
        self.assertNotIn("finalized_at", read_json(state_path))
        self.assertEqual(read_json(current_json)["generation_id"], pre_report["generation_id"])
        self.assertFalse(os.path.exists(b_path))

        # 3. Default clock (now=None) straddling cutoff must agree between finalization evaluation and rendered report.
        times = iter([
            dt.datetime(2026, 12, 25, 9, 59, 29, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 12, 25, 10, 0, 1, tzinfo=dt.timezone.utc),
        ])
        last_t = [dt.datetime(2026, 12, 25, 10, 0, 2, tzinfo=dt.timezone.utc)]

        def _advancing_resolve_now(now_override: str | None, tz: object) -> dt.datetime:
            if now_override:
                return session_mod.parse_clock_or_iso(now_override, tz, last_t[0])
            val = next(times, last_t[0])
            last_t[0] = val
            return val.astimezone(tz)

        with (
            mock.patch.object(session_mod, "resolve_now", side_effect=_advancing_resolve_now),
            mock.patch.object(report_mod, "utc_now_iso", return_value="2026-12-25T09:59:29Z"),
        ):
            fin_clock = report_mod.finalize_session(state_path, now=None, serve=False, host="127.0.0.1", port=None)
        with open(fin_clock["report"]["summary_md"], encoding="utf-8") as fh:
            clock_summary_md = fh.read()
        expected_badge = "`COMPLETE`" if fin_clock["completion_status"] == "complete" else "`IN PROGRESS`"
        self.assertIn(expected_badge, clock_summary_md)


if __name__ == "__main__":
    unittest.main()
