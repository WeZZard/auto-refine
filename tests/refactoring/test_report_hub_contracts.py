"""External CLI and HTTP characterization tests for report building and the streaming report hub."""

from __future__ import annotations

import os
import subprocess
import unittest
import urllib.error
import urllib.request
from unittest import mock

from _autorefine.report import build_report
from _autorefine.report import builder as report_builder_mod
from _autorefine.report.builder import trim_or_transcode_clip
from _autorefine.session import record_baseline_divergence, resolve_baseline_path
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text, write_json, write_text
from tests.support.media import make_solid_mp4
from tests.support.processes import run_cli, run_cli_json


class ReportAndHubContractTests(unittest.TestCase):
    def test_build_report_and_serve_reports_http_range_and_lifecycle(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        runs_root = os.path.join(tmp, "runs")
        os.makedirs(runs_root, exist_ok=True)
        session_dir = sb.paired_session(
            os.path.join("runs", "20261224T000000-hubdemo-macos"),
            destination_name="HubDemo",
            destination_platform="macOS",
        )
        before_png = sb.png("before.png", color="red")
        after_png = sb.png("after.png", color="green")
        run_cli_json(
            "exploration_map.py",
            "init",
            "--map",
            os.path.join(session_dir, "exploration_map.json"),
        )
        run_cli_json(
            "exploration_map.py",
            "upsert-node",
            "--map",
            os.path.join(session_dir, "exploration_map.json"),
            "--node-id",
            "s1",
            "--screen",
            "detail",
            "--environment-json",
            '{"appearance":"light"}',
            "--dataset-id",
            "standard",
        )
        run_cli_json(
            "exploration_map.py",
            "upsert-edge",
            "--map",
            os.path.join(session_dir, "exploration_map.json"),
            "--edge-id",
            "e1",
            "--kind",
            "launch",
            "--from-node",
            "entry",
            "--to-node",
            "s1",
        )
        run_cli_json(
            "defects.py",
            "record",
            "--session-dir",
            session_dir,
            "--defect-id",
            "d1",
            "--title",
            "Button clips at narrow width",
            "--category",
            "static",
            "--severity",
            "high",
            "--status",
            "fixed",
            "--round-id",
            "r1",
            "--node-ids",
            "s1",
            "--before-frame",
            before_png,
            "--after-frame",
            after_png,
            "--what-changed",
            "Adjusted toolbar spacing.",
        )

        report_out = run_cli_json("build_report.py", "--session-dir", session_dir)
        self.assertTrue(os.path.isfile(report_out["index_html"]))
        self.assertTrue(os.path.isfile(report_out["summary_md"]))
        manifest = read_json(report_out["manifest_json"])
        self.assertEqual(manifest["session_id"], os.path.basename(session_dir))
        self.assertIn("Button clips at narrow width", read_text(report_out["summary_md"]))

        # Drop a deterministic sample binary in report/media to verify HTTP 206 Byte-Range streaming.
        media_dir = os.path.join(session_dir, "report", "media")
        os.makedirs(media_dir, exist_ok=True)
        sample_bin = os.path.join(media_dir, "sample.bin")
        with open(sample_bin, "wb") as fh:
            fh.write(b"0123456789abcdefghijklmnopqrstuvwxyz")

        state_file = os.path.join(tmp, "server.json")
        session_id = os.path.basename(session_dir)

        started = run_cli_json(
            "serve_reports.py",
            "ensure",
            "--runs-root",
            runs_root,
            "--state-file",
            state_file,
            "--host",
            "127.0.0.1",
            "--session",
            session_id,
            "--json",
        )
        try:
            self.assertTrue(started["running"])
            port = int(started["port"])
            base = f"http://127.0.0.1:{port}"

            # 1. Status reports running
            st = run_cli_json(
                "serve_reports.py",
                "status",
                "--runs-root",
                runs_root,
                "--state-file",
                state_file,
                "--json",
            )
            self.assertTrue(st["running"])
            self.assertEqual(st["port"], port)

            # 2. Sessions Hub HTML renders at /
            with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                hub_html = resp.read().decode("utf-8", errors="replace")
                self.assertIn(session_id, hub_html)

            # 3. Direct session index renders at /runs/<session_id>/
            with urllib.request.urlopen(f"{base}/runs/{session_id}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("HubDemo", resp.read().decode("utf-8", errors="replace"))

            # 4. Byte-Range streaming: bounded, suffix, HEAD, unsatisfiable (416), and stale If-Range (200)
            req = urllib.request.Request(
                f"{base}/runs/{session_id}/media/sample.bin",
                headers={"Range": "bytes=4-13"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), b"456789abcd")
                self.assertEqual(resp.headers.get("Content-Range"), "bytes 4-13/36")

            suffix_req = urllib.request.Request(
                f"{base}/runs/{session_id}/media/sample.bin",
                headers={"Range": "bytes=-6"},
            )
            with urllib.request.urlopen(suffix_req, timeout=5) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), b"uvwxyz")
                self.assertEqual(resp.headers.get("Content-Range"), "bytes 30-35/36")

            head_req = urllib.request.Request(
                f"{base}/runs/{session_id}/media/sample.bin",
                method="HEAD",
            )
            with urllib.request.urlopen(head_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"")
                self.assertEqual(resp.headers.get("Content-Length"), "36")

            unsat_req = urllib.request.Request(
                f"{base}/runs/{session_id}/media/sample.bin",
                headers={"Range": "bytes=999-1000"},
            )
            with self.assertRaises(urllib.error.HTTPError) as unsat_ctx:
                urllib.request.urlopen(unsat_req, timeout=5)
            unsat_ctx.exception.close()
            self.assertEqual(unsat_ctx.exception.code, 416)

            stale_if_range_req = urllib.request.Request(
                f"{base}/runs/{session_id}/media/sample.bin",
                headers={"Range": "bytes=0-3", "If-Range": '"mismatch-etag"'},
            )
            with urllib.request.urlopen(stale_if_range_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"0123456789abcdefghijklmnopqrstuvwxyz")

            # 5. Path traversal outside served report directory is rejected with 403 even when target exists on disk
            runs_canary = write_text(os.path.join(runs_root, "secret_canary.txt"), "top-secret-runs-canary\n")
            session_canary = write_text(os.path.join(session_dir, "secret_canary.txt"), "top-secret-session-canary\n")
            self.assertTrue(os.path.isfile(runs_canary))
            self.assertTrue(os.path.isfile(session_canary))
            for rel_escape in ("../secret_canary.txt", "../../secret_canary.txt"):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/runs/{session_id}/{rel_escape}", timeout=5)
                ctx.exception.close()
                self.assertEqual(ctx.exception.code, 403)
        finally:
            stopped = run_cli_json(
                "serve_reports.py",
                "stop",
                "--runs-root",
                runs_root,
                "--state-file",
                state_file,
                "--json",
            )
            self.assertTrue(stopped.get("stopped"))

        after = run_cli_json(
            "serve_reports.py",
            "status",
            "--runs-root",
            runs_root,
            "--state-file",
            state_file,
            "--json",
        )
        self.assertFalse(after["running"])

    def test_rebuild_report_isolates_media_with_independent_inodes(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_dir = sb.paired_session("session", destination_name="MediaDemo", destination_platform="macOS")
        sb.exploration_map(os.path.join(session_dir, "exploration_map.json"))
        before_png = sb.png("recordings/before.png", color="red")
        after_png = sb.png("recordings/after.png", color="green")
        before_mp4 = make_solid_mp4(sb.path("recordings/before.mp4"), "red", seconds=0.2)
        after_mp4 = make_solid_mp4(sb.path("recordings/after.mp4"), "green", seconds=0.2)
        with open(before_png, "rb") as fh:
            orig_png_bytes = fh.read()
        with open(before_mp4, "rb") as fh:
            orig_mp4_bytes = fh.read()

        run_cli_json(
            "defects.py",
            "record",
            "--session-dir",
            session_dir,
            "--defect-id",
            "d1",
            "--title",
            "Transition stutters",
            "--category",
            "motion",
            "--severity",
            "high",
            "--status",
            "fixed",
            "--round-id",
            "r1",
            "--node-ids",
            "s0",
            "--edge-ids",
            "e0",
            "--before-frame",
            before_png,
            "--after-frame",
            after_png,
            "--before-video",
            before_mp4,
            "--after-video",
            after_mp4,
        )

        run_cli_json("build_report.py", "--session-dir", session_dir, "--no-video-stitch")
        dst_png = os.path.join(session_dir, "report", "media", "e0", "d1", "before.png")
        dst_mp4 = os.path.join(session_dir, "report", "media", "e0", "d1", "before.mp4")
        self.assertTrue(os.path.isfile(dst_png))
        self.assertTrue(os.path.isfile(dst_mp4))
        self.assertNotEqual(os.stat(before_png).st_ino, os.stat(dst_png).st_ino)
        self.assertNotEqual(os.stat(before_mp4).st_ino, os.stat(dst_mp4).st_ino)

        # Mutate packaged report media and rebuild with video stitching; source recordings must stay untouched.
        with open(dst_png, "ab") as fh:
            fh.write(b"mutated-report-copy")
        with open(dst_mp4, "ab") as fh:
            fh.write(b"mutated-report-video")

        run_cli_json("build_report.py", "--session-dir", session_dir)
        self.assertNotEqual(os.stat(before_png).st_ino, os.stat(dst_png).st_ino)
        self.assertNotEqual(os.stat(before_mp4).st_ino, os.stat(dst_mp4).st_ino)
        self.assertTrue(os.path.isfile(os.path.join(session_dir, "report", "media", "e0", "d1", "compare.mp4")))
        with open(before_png, "rb") as fh:
            self.assertEqual(fh.read(), orig_png_bytes)
        with open(before_mp4, "rb") as fh:
            self.assertEqual(fh.read(), orig_mp4_bytes)

    def test_transcode_failure_preserves_existing_media_without_temp_files(self) -> None:
        tmp = make_temp_dir(self)
        dst_dir = os.path.join(tmp, "report", "media")
        os.makedirs(dst_dir, exist_ok=True)
        dst_mp4 = os.path.join(dst_dir, "before.mp4")
        with open(dst_mp4, "wb") as fh:
            fh.write(b"existing-valid-payload")
        bad_src = write_text(os.path.join(tmp, "corrupt.mp4"), "not-a-video")

        with self.assertRaises(subprocess.CalledProcessError):
            trim_or_transcode_clip(bad_src, dst_mp4)

        with open(dst_mp4, "rb") as fh:
            self.assertEqual(fh.read(), b"existing-valid-payload")
        self.assertEqual(os.listdir(dst_dir), ["before.mp4"])

    def test_build_report_fails_on_corrupt_state_json(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_dir = sb.paired_session("session")
        sb.exploration_map(os.path.join(session_dir, "exploration_map.json"))
        write_text(os.path.join(session_dir, "state.json"), "{corrupt json")

        proc = run_cli("build_report.py", "--session-dir", session_dir)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("JSONDecodeError", proc.stderr)
        self.assertFalse(os.path.isfile(os.path.join(session_dir, "report", "index.html")))
        self.assertFalse(os.path.isfile(os.path.join(session_dir, "report", "summary.md")))

    def test_build_report_respects_explicit_empty_baseline_without_default_fallthrough(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_dir = sb.paired_session(
            os.path.join(".auto-refine", "runs", "20261224T000000-emptybase-macos"),
            destination_name="EmptyBaseApp",
            destination_target="TestAppMac",
            destination_platform="macOS",
        )
        sb.exploration_map(os.path.join(session_dir, "exploration_map.json"))

        default_baseline = resolve_baseline_path(tmp, "TestAppMac", "macOS")
        record_baseline_divergence(
            default_baseline,
            divergence_id="unrelated_default_divergence",
            summary="Should not bleed from default baseline.",
            backport_suggestion="Do not apply.",
            edge_id="e0",
        )

        explicit_rel = os.path.join(".auto-refine", "baselines", "explicit-empty.json")
        write_json(os.path.join(tmp, explicit_rel), {"schema_version": 1, "divergences": []})
        write_json(os.path.join(session_dir, "manifest.json"), {"baseline_ref": explicit_rel})

        report_out = run_cli_json("build_report.py", "--session-dir", session_dir)
        summary_txt = read_text(report_out["summary_md"])
        html_txt = read_text(report_out["index_html"])
        self.assertNotIn("unrelated_default_divergence", summary_txt)
        self.assertNotIn("unrelated_default_divergence", html_txt)
        self.assertNotIn("App-Only Fixes", summary_txt)

    def test_failed_report_rebuild_keeps_served_report_intact(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        session_dir = sb.paired_session("session", destination_name="RebuildDemo", destination_platform="macOS")
        sb.exploration_map(os.path.join(session_dir, "exploration_map.json"))

        first = run_cli_json("build_report.py", "--session-dir", session_dir)
        orig_html = read_text(first["index_html"])
        orig_md = read_text(first["summary_md"])
        self.assertIn("RebuildDemo", orig_html)
        self.assertIn("RebuildDemo", orig_md)

        with mock.patch.object(report_builder_mod, "_read_template", side_effect=OSError("missing template")):
            with self.assertRaises(OSError):
                build_report(session_dir=session_dir)

        self.assertEqual(read_text(first["index_html"]), orig_html)
        self.assertEqual(read_text(first["summary_md"]), orig_md)


if __name__ == "__main__":
    unittest.main()
