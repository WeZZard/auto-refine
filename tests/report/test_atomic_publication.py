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

        real_stage = report_mod.ReportBuilder.stage
        injected = {"done": False}

        def _build_with_concurrent_defect(self_builder: object) -> dict[str, object]:
            out = real_stage(self_builder)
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

        with mock.patch.object(report_mod.ReportBuilder, "stage", autospec=True, side_effect=_build_with_concurrent_defect):
            summary = report_mod.finalize_session(state_path, now=None, serve=False, host="127.0.0.1", port=None)

        self.assertTrue(injected["done"])
        self.assertEqual(summary["completion_status"], "in_progress")
        persisted_state = read_json(state_path)
        self.assertEqual(persisted_state["final_completion_status"], "in_progress")

    def test_report_builder_aborts_on_mid_build_session_mutation_and_propagates_fsync_failure(self) -> None:
        from _autorefine import report as report_mod
        from _autorefine.ledgers import record_defect

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("session", destination_name="SnapCoherent", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        initial = build_report(session_dir=sdir)

        # Inject a new open defect right between validation and projection during ReportBuilder.build().
        real_project = report_mod.GraphTopologyBuilder.project_v2_session
        injected = {"done": False}

        def _mutate_during_projection(session_dir: str, raw_map: dict[str, object], **kwargs: object) -> dict[str, object]:
            if not injected["done"]:
                injected["done"] = True
                record_defect(
                    os.path.join(sdir, "defects.json"),
                    defect_id="mid_build_defect",
                    title="Open defect injected mid-build",
                    category="static",
                    severity="high",
                    status="open",
                    edge_ids=["e0"],
                    node_ids=["s0"],
                )
            return real_project(session_dir, raw_map, **kwargs)

        with mock.patch.object(report_mod.GraphTopologyBuilder, "project_v2_session", side_effect=_mutate_during_projection):
            with self.assertRaises(RuntimeError):
                build_report(session_dir=sdir)

        self.assertTrue(injected["done"])
        current = read_json(os.path.join(sdir, "report", "current.json"))
        self.assertEqual(
            current["generation_id"],
            initial["generation_id"],
            "ReportBuilder published an internally inconsistent generation despite mid-build defect injection",
        )

        # File fsync error must propagate and leave previous committed generation intact.
        sdir_fs = sb.paired_session("session_fsync", destination_name="FsyncTest", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir_fs, "exploration_map.json"))
        first_fs = build_report(session_dir=sdir_fs)
        fsync_failed = {"done": False}

        def _fail_fsync(_fd: int) -> None:
            fsync_failed["done"] = True
            raise OSError("simulated storage fsync I/O error")

        with mock.patch("os.fsync", side_effect=_fail_fsync):
            with self.assertRaises(OSError):
                build_report(session_dir=sdir_fs)
        self.assertTrue(fsync_failed["done"])
        self.assertEqual(
            read_json(os.path.join(sdir_fs, "report", "current.json"))["generation_id"],
            first_fs["generation_id"],
        )

    def test_finalize_session_fails_closed_on_retry_exhaustion_and_html_title_cannot_hijack_placeholders(self) -> None:
        from _autorefine import report as report_mod
        from _autorefine.ledgers import record_behavior_verdict, record_defect
        from _autorefine.session import record_round_state
        from tests.support.builders import controller_args

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        repo_dir = os.path.dirname(os.path.dirname(cfg))
        proto = os.path.join(repo_dir, "p.html")
        with open(proto, "w", encoding="utf-8") as fh:
            fh.write("<p>P</p>\n")
        boot = sb.bootstrap(
            cfg,
            "--mode", "rounds", "--rounds", "1",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build.",
            task="exhaust",
        )
        sdir = boot["session_dir"]
        state_path = boot["state_path"]
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        src_png = sb.png("src_e0.png", color="green")
        app_png = sb.png("app_e0.png", color="green")
        sb.behavior(sdir, "b1", frames=[src_png], edge_id="e0")
        sb.observation(sdir, "b1", frames=[app_png], then_app="Works.")
        record_behavior_verdict(
            os.path.join(sdir, "behaviors.json"),
            behavior_id="b1",
            status="implemented",
            judges=[{"judge": "judge_1", "verdict": "implemented"}, {"judge": "judge_2", "verdict": "implemented"}],
            _internal_verified_reconcile=True,
        )
        record_round_state(
            state_path, controller_args("record-round", "--state", state_path, "--round-id", "r1", "--status", "pass")
        )

        # Mutate session on every build attempt so retries exhaust; finalize_session MUST fail closed (never commit complete).
        real_stage = report_mod.ReportBuilder.stage
        counter = {"n": 0}

        def _always_mutate_during_build(self_builder: object) -> dict[str, object]:
            out = real_stage(self_builder)
            counter["n"] += 1
            record_defect(
                os.path.join(sdir, "defects.json"),
                defect_id=f"race_def_{counter['n']}",
                title=f"Concurrent defect {counter['n']}",
                category="static",
                severity="high",
                status="open",
                node_ids=["s0"],
            )
            return out

        with mock.patch.object(report_mod.ReportBuilder, "stage", autospec=True, side_effect=_always_mutate_during_build):
            with self.assertRaises(RuntimeError):
                report_mod.finalize_session(state_path, now=None, serve=False, host="127.0.0.1", port=None)

        self.assertIsNone(read_json(state_path).get("final_completion_status"))

        # Literal template placeholders in app_name must not hijack subsequent template substitutions.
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

    def test_report_builder_uses_single_snapshot_and_hashes_custom_map_path(self) -> None:
        from _autorefine import report as report_mod
        from _autorefine.ledgers import init_defects_file, record_defect

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("transient_snap", destination_name="TransientSnap", destination_platform="macOS")
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        defects_path = os.path.join(sdir, "defects.json")
        init_defects_file(defects_path)
        with open(defects_path, "rb") as fh:
            orig_defects_bytes = fh.read()

        # Transient open defect inserted after validation and reverted before commit must NOT produce a contradictory report.
        real_project = report_mod.GraphTopologyBuilder.project_v2_session
        toggled = {"done": False}

        def _toggle_defect_during_projection(session_dir: str, raw_map: dict[str, object], **kwargs: object) -> dict[str, object]:
            if not toggled["done"]:
                toggled["done"] = True
                record_defect(
                    defects_path, defect_id="transient_d1", title="Transient open defect",
                    category="static", severity="high", status="open", edge_ids=["e0"], node_ids=["s0"],
                )
            res = real_project(session_dir, raw_map, **kwargs)
            with open(defects_path, "wb") as fh:
                fh.write(orig_defects_bytes)
            return res

        with mock.patch.object(report_mod.GraphTopologyBuilder, "project_v2_session", side_effect=_toggle_defect_during_projection):
            try:
                out = build_report(session_dir=sdir)
                # If build succeeded from the initial coherent snapshot, it must report 0 defects (consistent with validation!).
                self.assertEqual(out["stats"]["defects_total"], 0)
            except RuntimeError:
                pass
        self.assertTrue(toggled["done"])

        # Custom --map override mutation mid-build must abort publication.
        alt_map = os.path.join(sdir, "alt_map.json")
        sb.exploration_map(alt_map)
        mutated_alt = {"done": False}

        def _mutate_alt_map(session_dir: str, raw_map: dict[str, object], **kwargs: object) -> dict[str, object]:
            if not mutated_alt["done"]:
                mutated_alt["done"] = True
                data = read_json(alt_map)
                data["edges"][0]["status"] = "pending"
                report_mod.save_json(alt_map, data)
            return real_project(session_dir, raw_map, **kwargs)

        with mock.patch.object(report_mod.GraphTopologyBuilder, "project_v2_session", side_effect=_mutate_alt_map):
            with self.assertRaises(RuntimeError):
                build_report(session_dir=sdir, map_path=alt_map)
        self.assertTrue(mutated_alt["done"])

    def test_finalize_session_stages_without_publishing_failed_retries_forwards_clock_and_commits_state_before_baseline(self) -> None:
        from _autorefine import report as report_mod
        from _autorefine.ledgers import record_behavior_verdict, record_defect
        from _autorefine.session import record_round_state, resolve_baseline_path
        from tests.support.builders import controller_args

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        repo_dir = os.path.dirname(os.path.dirname(cfg))
        proto = os.path.join(repo_dir, "p2.html")
        with open(proto, "w", encoding="utf-8") as fh:
            fh.write("<p>P2</p>\n")
        boot = sb.bootstrap(
            cfg,
            "--mode", "until", "--until", "2026-12-25T10:00:00Z", "--now", "2026-12-25T09:00:00Z",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build.",
            task="stage-fin",
        )
        sdir = boot["session_dir"]
        state_path = boot["state_path"]
        sb.exploration_map(os.path.join(sdir, "exploration_map.json"))
        src_png = sb.png("src_e0.png", color="green")
        app_png = sb.png("app_e0.png", color="green")
        sb.behavior(sdir, "b1", frames=[src_png], edge_id="e0")
        sb.observation(sdir, "b1", frames=[app_png], then_app="Works.")
        record_behavior_verdict(
            os.path.join(sdir, "behaviors.json"),
            behavior_id="b1", status="implemented",
            judges=[{"judge": "judge_1", "verdict": "implemented"}, {"judge": "judge_2", "verdict": "implemented"}],
            _internal_verified_reconcile=True,
        )
        record_round_state(
            state_path, controller_args("record-round", "--state", state_path, "--round-id", "r1", "--status", "pass")
        )
        pre_report = build_report(session_dir=sdir)

        # 1. Failed retries must NOT publish intermediate generations into current.json.
        real_stage = report_mod.ReportBuilder.stage if hasattr(report_mod.ReportBuilder, "stage") else None
        counter = {"n": 0}
        target_attr = "stage" if real_stage is not None else "build"
        real_fn = getattr(report_mod.ReportBuilder, target_attr)

        def _always_mutate(self_builder: object) -> object:
            out = real_fn(self_builder)
            counter["n"] += 1
            record_defect(
                os.path.join(sdir, "defects.json"),
                defect_id=f"staged_race_{counter['n']}", title=f"Race {counter['n']}",
                category="static", severity="high", status="open", node_ids=["s0"],
            )
            return out

        with mock.patch.object(report_mod.ReportBuilder, target_attr, autospec=True, side_effect=_always_mutate):
            with self.assertRaises(RuntimeError):
                report_mod.finalize_session(state_path, now="2026-12-25T10:30:00Z", serve=False, host="127.0.0.1", port=None)

        self.assertEqual(
            read_json(os.path.join(sdir, "report", "current.json"))["generation_id"],
            pre_report["generation_id"],
            "Failed finalize retries published intermediate generations into current.json",
        )

        # 2. Failure saving state.json must NOT leave a completed baseline behind.
        with open(os.path.join(sdir, "defects.json"), "w", encoding="utf-8") as fh:
            fh.write('{"schema_version": 1, "defects": []}\n')
        real_save_json = report_mod.save_json
        b_path = resolve_baseline_path(repo_dir, "TestApp", "macOS")
        if os.path.exists(b_path):
            os.unlink(b_path)

        def _fail_state_save(path: str, payload: object) -> None:
            if os.path.abspath(path) == os.path.abspath(state_path):
                raise OSError("simulated state save failure")
            real_save_json(path, payload)

        with mock.patch.object(report_mod, "save_json", side_effect=_fail_state_save):
            with self.assertRaises(OSError):
                report_mod.finalize_session(state_path, now="2026-12-25T10:30:00Z", serve=False, host="127.0.0.1", port=None)
        self.assertFalse(
            os.path.isfile(b_path) and read_json(b_path).get("completed"),
            "Failed finalization state save left a completed baseline certified on disk",
        )

        # 3. Successful finalize with --now past cutoff must embed matching completion_status in the built report.
        summary = report_mod.finalize_session(state_path, now="2026-12-25T10:30:00Z", serve=False, host="127.0.0.1", port=None)
        self.assertEqual(summary["completion_status"], "complete")
        with open(summary["report"]["summary_md"], encoding="utf-8") as fh:
            summary_md = fh.read()
        self.assertIn("`COMPLETE`", summary_md)

    def test_report_build_pins_referenced_media_propagates_fsync_stat_io_and_finalization_rolls_back_cleanly(self) -> None:
        import datetime as dt
        import errno
        from _autorefine import report as report_mod, session as session_mod
        from _autorefine.exploration_map import init_exploration_map, upsert_edge, upsert_node
        from _autorefine.ledgers import record_behavior_verdict
        from _autorefine.session import record_round_state, resolve_baseline_path
        from tests.support.builders import controller_args

        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        cfg = sb.project()
        repo_dir = os.path.dirname(os.path.dirname(cfg))
        proto = os.path.join(repo_dir, "proto_h12.html")
        with open(proto, "w", encoding="utf-8") as fh:
            fh.write("<p>Proto</p>\n")

        boot = sb.bootstrap(
            cfg,
            "--mode", "until", "--until", "2026-12-25T10:00:00Z", "--now", "2026-12-25T09:00:00Z",
            "--source-path", proto, "--source-kind", "prototype",
            "--instruction", "Build.",
            task="h12-verify",
        )
        sdir = boot["session_dir"]
        state_path = boot["state_path"]
        shared_img = sb.png("shared_frame.png", color="green")
        replacement_img = sb.png("replacement_frame.png", color="red")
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

        # 1. Media mutation mid-build (shared image replaced between baseline and final packaging) must fail publication.
        with open(replacement_img, "rb") as fh:
            replacement_bytes = fh.read()
        with open(shared_img, "rb") as fh:
            original_bytes = fh.read()
        real_pkg_snap = report_mod.MediaPackager.package_snapshot
        mutated_media = {"done": False}

        def _mutate_shared_after_baseline(self_pkg: object, snap: object, dst_dir: str, prefix: str) -> object:
            out = real_pkg_snap(self_pkg, snap, dst_dir, prefix)
            if prefix == "baseline" and not mutated_media["done"]:
                mutated_media["done"] = True
                with open(shared_img, "wb") as wfh:
                    wfh.write(replacement_bytes)
            return out

        try:
            with mock.patch.object(report_mod.MediaPackager, "package_snapshot", autospec=True, side_effect=_mutate_shared_after_baseline):
                with self.assertRaises(report_mod.ReportBuildMutationError):
                    build_report(session_dir=sdir)
        finally:
            with open(shared_img, "wb") as wfh:
                wfh.write(original_bytes)
        self.assertTrue(mutated_media["done"])

        # 2. _fsync_tree must propagate root os.stat EIO instead of silently skipping tree sync.
        media_dir = os.path.join(tmp, "fsync_eio_dir")
        os.makedirs(media_dir, exist_ok=True)
        real_stat = os.stat

        def _stat_eio(path: object, *args: object, **kwargs: object) -> os.stat_result:
            if os.path.abspath(str(path)) == os.path.abspath(media_dir):
                raise OSError(errno.EIO, "simulated root stat I/O error", str(path))
            return real_stat(path, *args, **kwargs)

        with mock.patch.object(os, "stat", side_effect=_stat_eio):
            with self.assertRaises(OSError) as eio_cm:
                report_mod._fsync_tree(media_dir)
        self.assertEqual(eio_cm.exception.errno, errno.EIO)

        # 3. Failure committing current.json must NOT leave state.json finalized or baseline created.
        pre_report = build_report(session_dir=sdir)
        b_path = resolve_baseline_path(repo_dir, "TestApp", "macOS")
        if os.path.exists(b_path):
            os.unlink(b_path)
        current_json = os.path.join(sdir, "report", "current.json")
        real_save_json = report_mod.save_json

        def _fail_current_save(path: str, payload: object) -> None:
            if os.path.abspath(path) == os.path.abspath(current_json):
                raise OSError("simulated current.json failure")
            real_save_json(path, payload)

        with mock.patch.object(report_mod, "save_json", side_effect=_fail_current_save):
            with self.assertRaises(OSError):
                report_mod.finalize_session(state_path, now="2026-12-25T10:30:00Z", serve=False, host="127.0.0.1", port=None)
        self.assertNotIn("finalized_at", read_json(state_path), "Failed current.json commit left state.json finalized")
        self.assertEqual(read_json(current_json)["generation_id"], pre_report["generation_id"])
        self.assertFalse(os.path.exists(b_path))

        # 4. Baseline rejection (invalidated lock_manifest.json) must NOT leave state.json finalized or report advanced.
        lock_manifest_path = os.path.join(sdir, "source", "lock_manifest.json")
        with open(lock_manifest_path, "rb") as fh:
            saved_lock_bytes = fh.read()
        try:
            report_mod.save_json(lock_manifest_path, {"invalidated": True, "reason": "test"})
            with self.assertRaises(ValueError):
                report_mod.finalize_session(state_path, now="2026-12-25T10:30:00Z", serve=False, host="127.0.0.1", port=None)
            self.assertNotIn("finalized_at", read_json(state_path), "Baseline rejection left state.json finalized")
            self.assertEqual(read_json(current_json)["generation_id"], pre_report["generation_id"])
            self.assertFalse(os.path.exists(b_path))
        finally:
            with open(lock_manifest_path, "wb") as fh:
                fh.write(saved_lock_bytes)

        # 5. Default clock (now=None) straddling cutoff must agree between finalization evaluation and rendered report.
        times = iter([
            dt.datetime(2026, 12, 25, 9, 59, 29, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 12, 25, 10, 0, 1, tzinfo=dt.timezone.utc),
            dt.datetime(2026, 12, 25, 10, 0, 2, tzinfo=dt.timezone.utc),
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
        self.assertIn(
            expected_badge,
            clock_summary_md,
            f"Finalization status ({fin_clock['completion_status']}) disagreed with report badge:\n{clock_summary_md}",
        )


if __name__ == "__main__":
    unittest.main()
