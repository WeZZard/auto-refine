"""External CLI and HTTP characterization tests for report building and the streaming report hub."""

from __future__ import annotations

import os
import subprocess
import unittest
import urllib.error
import urllib.request
import warnings
from unittest import mock

from _autorefine.report import build_report
from _autorefine import report as report_builder_mod
from _autorefine.report import trim_or_transcode_clip
from _autorefine.session import record_baseline_divergence, resolve_baseline_path
from tests.support.builders import SessionBuilder
from tests.support.files import make_temp_dir, read_json, read_text, write_json, write_text
from tests.support.media import make_solid_mp4
from tests.support.processes import command_env, run_cli, run_cli_json


class ReportAndHubContractTests(unittest.TestCase):
    def test_offline_theme_toggle_syncs_across_viewports_and_survives_reload(self) -> None:
        tmp = make_temp_dir(self)
        report = build_report(SessionBuilder(tmp).paired_session())["index_html"]
        hub = write_text(os.path.join(tmp, "hub.html"), report_builder_mod.SessionDiscovery(tmp).render_html())
        script = r"""
        const assert = require("node:assert/strict");
        const {pathToFileURL} = require("node:url");
        const {chromium} = require("playwright");
        (async () => {
          const browser = await chromium.launch({executablePath: process.env.PLAYWRIGHT_EXECUTABLE_PATH});
          try {
            for (const file of process.argv.slice(1)) {
              const page = await browser.newPage({offline: true, colorScheme: "light"});
              page.setDefaultTimeout(3000);
              await page.goto(pathToFileURL(file).href);
              const toggle = page.getByRole("button", {name: "Toggle theme"});
              const icon = toggle.locator("svg");
              const theme = () => page.evaluate(() => getComputedStyle(document.documentElement).colorScheme);
              const lightIcon = await icon.innerHTML();
              await toggle.click();
              const darkIcon = await icon.innerHTML();
              assert.notEqual(darkIcon, lightIcon, file);
              await page.setViewportSize({width: 390, height: 840});
              assert.equal(await icon.innerHTML(), darkIcon, file);
              await page.reload();
              assert.equal(await theme(), "dark", file);
              await toggle.click();
              await page.setViewportSize({width: 1280, height: 800});
              assert.equal(await icon.innerHTML(), lightIcon, file);
              await page.reload();
              assert.equal(await theme(), "light", file);

              await page.addInitScript(() => Object.defineProperty(window, "localStorage", {
                get() { throw new DOMException("Storage blocked", "SecurityError"); }
              }));
              await page.reload();
              await toggle.click();
              assert.equal(await theme(), "dark", file);
            }
          } finally { await browser.close(); }
        })();
        """
        env = command_env()
        proc = subprocess.run(["node", "-e", script, hub, report], env=env, capture_output=True, text=True, timeout=30)
        if not env.get("PLAYWRIGHT_EXECUTABLE_PATH") and "Executable doesn't exist" in proc.stderr:
            self.skipTest("Playwright Chromium is unavailable")
        self.assertEqual(proc.returncode, 0, proc.stderr)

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
            "autorefine.py", "exploration-map",
            "init",
            "--map",
            os.path.join(session_dir, "exploration_map.json"),
        )
        run_cli_json(
            "autorefine.py", "exploration-map",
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
            "autorefine.py", "exploration-map",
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
            "autorefine.py", "defects",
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

        report_out = run_cli_json("autorefine.py", "report", "build", "--session-dir", session_dir)
        self.assertTrue(os.path.isfile(report_out["index_html"]))
        self.assertTrue(os.path.isfile(report_out["summary_md"]))
        manifest = read_json(report_out["manifest_json"])
        self.assertEqual(manifest["session_id"], os.path.basename(session_dir))
        self.assertIn("Button clips at narrow width", read_text(report_out["summary_md"]))

        # Drop a deterministic sample binary in the active generation media directory to verify HTTP 206 Byte-Range streaming.
        media_dir = report_out["media_dir"]
        os.makedirs(media_dir, exist_ok=True)
        sample_bin = os.path.join(media_dir, "sample.bin")
        with open(sample_bin, "wb") as fh:
            fh.write(b"0123456789abcdefghijklmnopqrstuvwxyz")

        state_file = os.path.join(tmp, "server.json")
        session_id = os.path.basename(session_dir)

        started = run_cli_json(
            "autorefine.py", "report",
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
                "autorefine.py", "report",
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
                "autorefine.py", "report",
                "stop",
                "--runs-root",
                runs_root,
                "--state-file",
                state_file,
                "--json",
            )
            self.assertTrue(stopped.get("stopped"))

        after = run_cli_json(
            "autorefine.py", "report",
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
            "autorefine.py", "defects",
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

        first_out = run_cli_json("autorefine.py", "report", "build", "--session-dir", session_dir, "--no-video-stitch")
        dst_png = os.path.join(first_out["media_dir"], "e0", "d1", "before.png")
        dst_mp4 = os.path.join(first_out["media_dir"], "e0", "d1", "before.mp4")
        self.assertTrue(os.path.isfile(dst_png))
        self.assertTrue(os.path.isfile(dst_mp4))
        self.assertNotEqual(os.stat(before_png).st_ino, os.stat(dst_png).st_ino)
        self.assertNotEqual(os.stat(before_mp4).st_ino, os.stat(dst_mp4).st_ino)

        # Mutate packaged report media and rebuild with video stitching; source recordings must stay untouched.
        with open(dst_png, "ab") as fh:
            fh.write(b"mutated-report-copy")
        with open(dst_mp4, "ab") as fh:
            fh.write(b"mutated-report-video")

        second_out = run_cli_json("autorefine.py", "report", "build", "--session-dir", session_dir)
        dst_png2 = os.path.join(second_out["media_dir"], "e0", "d1", "before.png")
        dst_mp42 = os.path.join(second_out["media_dir"], "e0", "d1", "before.mp4")
        self.assertNotEqual(os.stat(before_png).st_ino, os.stat(dst_png2).st_ino)
        self.assertNotEqual(os.stat(before_mp4).st_ino, os.stat(dst_mp42).st_ino)
        self.assertTrue(os.path.isfile(os.path.join(second_out["media_dir"], "e0", "d1", "compare.mp4")))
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

        proc = run_cli("autorefine.py", "report", "build", "--session-dir", session_dir)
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

        report_out = run_cli_json("autorefine.py", "report", "build", "--session-dir", session_dir)
        summary_txt = read_text(report_out["summary_md"])
        html_txt = read_text(report_out["index_html"])
        self.assertNotIn("unrelated_default_divergence", summary_txt)
        self.assertNotIn("unrelated_default_divergence", html_txt)
        self.assertNotIn("Destination Fixes & Source Back-Port List", summary_txt)

    def test_failed_report_rebuild_keeps_served_report_intact(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        runs_root = os.path.join(tmp, "runs")
        os.makedirs(runs_root, exist_ok=True)
        session_dir = sb.paired_session(
            os.path.join("runs", "20261224T000001-rebuild-macos"),
            destination_name="RebuildDemo",
            destination_platform="macOS",
        )
        sb.exploration_map(os.path.join(session_dir, "exploration_map.json"))

        first = run_cli_json("autorefine.py", "report", "build", "--session-dir", session_dir)
        orig_html = read_text(first["index_html"])
        orig_md = read_text(first["summary_md"])
        self.assertIn("RebuildDemo", orig_html)
        self.assertIn("RebuildDemo", orig_md)

        state_file = os.path.join(tmp, "rebuild_server.json")
        session_id = os.path.basename(session_dir)
        started = run_cli_json(
            "autorefine.py", "report", "ensure",
            "--runs-root", runs_root, "--state-file", state_file,
            "--host", "127.0.0.1", "--session", session_id, "--json",
        )
        try:
            port = int(started["port"])
            with mock.patch.object(report_builder_mod, "_read_template", side_effect=OSError("missing template")):
                with self.assertRaises(OSError):
                    build_report(session_dir=session_dir)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/runs/{session_id}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read().decode("utf-8"), orig_html)
            self.assertEqual(read_text(first["summary_md"]), orig_md)
        finally:
            run_cli_json("autorefine.py", "report", "stop", "--runs-root", runs_root, "--state-file", state_file, "--json")

    def test_http_range_handler_uses_opened_descriptor_metadata_across_atomic_replacement(self) -> None:
        from _autorefine.report import ReportHubHandler, ReusableThreadingHTTPServer
        import io

        tmp = make_temp_dir(self)
        target = write_text(os.path.join(tmp, "payload.bin"), "123456789")
        replacement = write_text(os.path.join(tmp, "payload_short.bin"), "abc")

        real_fstat = os.fstat
        swapped = {"done": False}

        def _swap_during_fstat(fd: int) -> os.stat_result:
            if not swapped["done"]:
                swapped["done"] = True
                os.replace(replacement, target)
            return real_fstat(fd)

        # Build a minimal in-memory handler instance to test _serve_file_with_ranges directly.
        handler = ReportHubHandler.__new__(ReportHubHandler)
        handler.headers = {}  # type: ignore[assignment]
        handler.wfile = io.BytesIO()  # type: ignore[assignment]
        handler.close_connection = False
        recorded_head: list[tuple[int, int]] = []

        def _capture_head(status: int, content_type: str, content_length: int, extra_headers: object = None) -> None:
            recorded_head.append((status, content_length))

        handler._write_head = _capture_head  # type: ignore[method-assign]

        with mock.patch("os.fstat", side_effect=_swap_during_fstat):
            handler._serve_file_with_ranges(target, head_only=False)

        self.assertTrue(swapped["done"], "Fault injection must actually replace target after open() and before fstat()")
        self.assertEqual(len(recorded_head), 1)
        status, advertised_len = recorded_head[0]
        body = handler.wfile.getvalue()
        self.assertEqual(status, 200)
        self.assertEqual(advertised_len, 9)
        self.assertEqual(body, b"123456789")

    def test_offline_html_inlines_dagre_and_computes_non_overlapping_graph_layout(self) -> None:
        import json
        import re
        import subprocess
        from _autorefine.report import GraphTopologyBuilder, render_offline_html

        screens = [
            {"screen_id": "__entry__", "title": "Entry"},
            {"screen_id": "home", "title": "Home"},
            {"screen_id": "detail", "title": "Detail"},
            {"screen_id": "settings", "title": "Settings"},
        ]
        paths = [
            {
                "path_id": "e1", "title": "Launch", "entry_screen": "__entry__", "focus_screen": "home",
                "steps": [{"from_screen": "__entry__", "to_screen": "home", "action": "Launch"}],
                "defects": [{"scene_screen": "home"}],
            },
            {
                "path_id": "e2", "title": "Open Detail", "entry_screen": "home", "focus_screen": "detail",
                "steps": [
                    {"from_screen": "home", "to_screen": "detail", "action": "Open"},
                    {"from_screen": "detail", "to_screen": "detail", "action": "Refresh"},
                ],
                "defects": [],
            },
            {
                "path_id": "e3", "title": "Back Home", "entry_screen": "detail", "focus_screen": "home",
                "steps": [{"from_screen": "detail", "to_screen": "home", "action": "Back"}],
                "defects": [],
            },
            {
                "path_id": "e4", "title": "Launch Settings", "entry_screen": "__entry__", "focus_screen": "settings",
                "steps": [{"from_screen": "__entry__", "to_screen": "settings", "action": "Launch Settings"}],
                "defects": [],
            },
        ]
        topology = GraphTopologyBuilder.build_topology(screens, paths, root_screen="__entry__")
        html_doc = render_offline_html(
            {
                "session_id": "dagre-test",
                "app_name": "DagreDemo",
                "platform": "macOS",
                "root_screen": "__entry__",
                "screens": screens,
                "paths": paths,
                "rounds": [],
                "graph_topology": topology,
                "stats": {"screens_total": 4, "paths_total": 4, "paths_passed": 4, "defects_total": 0, "defects_fixed": 0},
            }
        )
        self.assertIn("computeDagreLayout", html_doc)
        self.assertIn("graphlib", html_doc)

        script_blocks = re.findall(r"<script>\s*([\s\S]*?)\s*</script>", html_doc)
        self.assertGreaterEqual(len(script_blocks), 2)
        dagre_block = script_blocks[-2]
        report_block = script_blocks[-1]
        fn_match = re.search(r"function computeDagreLayout[\s\S]*?\n  \}\n", report_block)
        path_match = re.search(r"function buildEdgeSvgPath[\s\S]*?\n  \}\n", report_block)
        self.assertIsNotNone(fn_match)
        self.assertIsNotNone(path_match)

        node_script = (
            "const vm = require('vm');\n"
            "const payload = JSON.parse(process.argv[1]);\n"
            "const ctx = { structuredClone: globalThis.structuredClone, Math, Number, String, Array, Map, Object };\n"
            "vm.runInNewContext(payload.dagre + '\\n' + payload.fn + '\\n' + payload.pathFn + "
            "'\\nglobalThis.__res = { computeDagreLayout, buildEdgeSvgPath };', ctx);\n"
            "const layout = ctx.__res.computeDagreLayout(payload.topology);\n"
            "const svgPaths = layout.edges.map(e => ctx.__res.buildEdgeSvgPath(e.points, e.reversed, e.edge_kind));\n"
            "process.stdout.write(JSON.stringify({ layout, svgPaths }));\n"
        )
        proc = subprocess.run(
            ["node", "-e", node_script, json.dumps({"dagre": dagre_block, "fn": fn_match.group(0), "pathFn": path_match.group(0), "topology": topology})],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        layout = result["layout"]
        self.assertEqual(len(layout["nodes"]), 4)
        self.assertEqual(len(layout["edges"]), 5)
        self.assertTrue(all(bool(d) for d in result["svgPaths"]))

        # Verify no two placed node boxes overlap.
        nodes = layout["nodes"]
        for i, a in enumerate(nodes):
            for b in nodes[i + 1 :]:
                separated = (
                    a["x"] + a["w"] <= b["x"]
                    or b["x"] + b["w"] <= a["x"]
                    or a["y"] + a["h"] <= b["y"]
                    or b["y"] + b["h"] <= a["y"]
                )
                self.assertTrue(separated, f"Nodes overlap: {a} vs {b}")

    def test_http_hub_redirects_session_alias_to_immutable_generation_url_across_rebuilds(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        runs_root = os.path.join(tmp, "runs")
        os.makedirs(runs_root, exist_ok=True)
        session_dir = sb.paired_session(
            os.path.join("runs", "20261224T010101-geniso-macos"),
            destination_name="GenIso",
            destination_platform="macOS",
        )
        sb.exploration_map(os.path.join(session_dir, "exploration_map.json"))
        gen_a = build_report(session_dir=session_dir)
        with open(os.path.join(gen_a["media_dir"], "asset.bin"), "wb") as fh:
            fh.write(b"GENERATION_A_PAYLOAD")

        state_file = os.path.join(tmp, "server.json")
        session_id = os.path.basename(session_dir)
        started = report_builder_mod.ensure_server(
            runs_root, host="127.0.0.1", state_file=state_file, session_id=session_id
        )
        try:
            port = int(started["port"])
            base = f"http://127.0.0.1:{port}"

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
                    return None

            opener = urllib.request.build_opener(_NoRedirect)
            with self.assertRaises(urllib.error.HTTPError) as redir_a:
                opener.open(f"{base}/runs/{session_id}/", timeout=5)
            self.assertEqual(redir_a.exception.code, 302)
            loc_a = redir_a.exception.headers.get("Location") or ""
            self.assertIn(f"/runs/{session_id}/g/{gen_a['generation_id']}/", loc_a)
            self.assertEqual(redir_a.exception.headers.get("Cache-Control"), "no-store")
            redir_a.exception.close()

            # Publish generation B with different asset bytes under the same relative path.
            gen_b = build_report(session_dir=session_dir)
            self.assertNotEqual(gen_a["generation_id"], gen_b["generation_id"])
            with open(os.path.join(gen_b["media_dir"], "asset.bin"), "wb") as fh:
                fh.write(b"GENERATION_B_NEW")

            # Generation A's immutable URL must still serve generation A's exact bytes and immutable cache headers.
            with urllib.request.urlopen(
                f"{base}/runs/{session_id}/g/{gen_a['generation_id']}/media/asset.bin", timeout=5
            ) as resp_a:
                self.assertEqual(resp_a.status, 200)
                self.assertEqual(resp_a.read(), b"GENERATION_A_PAYLOAD")
                self.assertIn("immutable", resp_a.headers.get("Cache-Control") or "")
                self.assertIn(gen_a["generation_id"], resp_a.headers.get("ETag") or "")

            # Session alias now points to generation B, whose immutable URL serves generation B's bytes.
            with self.assertRaises(urllib.error.HTTPError) as redir_b:
                opener.open(f"{base}/runs/{session_id}/", timeout=5)
            self.assertEqual(redir_b.exception.code, 302)
            self.assertIn(f"/runs/{session_id}/g/{gen_b['generation_id']}/", redir_b.exception.headers.get("Location") or "")
            redir_b.exception.close()

            with urllib.request.urlopen(
                f"{base}/runs/{session_id}/g/{gen_b['generation_id']}/media/asset.bin", timeout=5
            ) as resp_b:
                self.assertEqual(resp_b.status, 200)
                self.assertEqual(resp_b.read(), b"GENERATION_B_NEW")
        finally:
            report_builder_mod.stop_server(runs_root, state_file=state_file)

    def test_concurrent_ensure_server_starts_single_process_and_cleans_up_timed_out_child(self) -> None:
        import threading

        tmp = make_temp_dir(self)
        runs_root = os.path.join(tmp, "runs")
        os.makedirs(runs_root, exist_ok=True)
        state_file = os.path.join(tmp, "server.json")

        barrier = threading.Barrier(3)
        results: list[dict[str, object]] = []
        errors: list[BaseException] = []
        guard = threading.Lock()

        def _ensure() -> None:
            try:
                barrier.wait(timeout=5.0)
                res = report_builder_mod.ensure_server(runs_root, host="127.0.0.1", state_file=state_file)
                with guard:
                    results.append(res)
            except BaseException as exc:  # pragma: no cover - surfaced below
                with guard:
                    errors.append(exc)

        threads = [threading.Thread(target=_ensure) for _ in range(3)]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15.0)
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 3)
            pids = {r["pid"] for r in results}
            ports = {r["port"] for r in results}
            self.assertEqual(len(pids), 1, f"Concurrent ensure_server spawned multiple servers: {pids}")
            self.assertEqual(len(ports), 1, f"Concurrent ensure_server returned divergent ports: {ports}")
            health = report_builder_mod.ReportHubServer.probe_health("127.0.0.1", int(results[0]["port"]), runs_root)
            self.assertIsNotNone(health)
            self.assertGreaterEqual(int(health.get("protocol_version") or 0), 2)
        finally:
            report_builder_mod.stop_server(runs_root, state_file=state_file)

        # Verify a timed-out startup terminates its spawned child process before raising.
        timeout_state = os.path.join(tmp, "timeout_server.json")
        fake_proc = mock.MagicMock()
        fake_proc.pid = 424242
        fake_proc.poll.return_value = None
        with (
            mock.patch.object(report_builder_mod.subprocess, "Popen", return_value=fake_proc),
            mock.patch.object(report_builder_mod.ReportHubServer, "probe_health", return_value=None),
        ):
            with self.assertRaises(RuntimeError):
                report_builder_mod.ensure_server(
                    runs_root, host="127.0.0.1", state_file=timeout_state, wait_timeout=0.05
                )
        self.assertTrue(
            fake_proc.terminate.called or fake_proc.kill.called,
            "Timed-out ensure_server must terminate the spawned child process",
        )

    def test_generation_redirect_preserves_query_params_and_port_zero_reuses_live_server(self) -> None:
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        runs_root = os.path.join(tmp, "runs")
        os.makedirs(runs_root, exist_ok=True)
        session_dir = sb.paired_session(
            os.path.join("runs", "20261224T020202-qparam-macos"),
            destination_name="QParam",
            destination_platform="macOS",
        )
        sb.exploration_map(os.path.join(session_dir, "exploration_map.json"))
        gen = build_report(session_dir=session_dir)
        session_id = os.path.basename(session_dir)
        state_file = os.path.join(tmp, "server.json")

        caught = self.enterContext(warnings.catch_warnings(record=True, action="always", category=ResourceWarning))
        started = report_builder_mod.ensure_server(
            runs_root, host="127.0.0.1", port=0, state_file=state_file, session_id=session_id
        )
        try:
            # Explicit port=0 on a second ensure_server must reuse the live server instead of starting another.
            reused = report_builder_mod.ensure_server(
                runs_root, host="127.0.0.1", port=0, state_file=state_file, session_id=session_id
            )
            self.assertTrue(reused.get("reused"), "ensure_server(port=0) failed to reuse existing healthy server")
            self.assertEqual(reused["pid"], started["pid"])
            self.assertEqual(reused["port"], started["port"])

            class _NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
                    return None

            opener = urllib.request.build_opener(_NoRedirect)
            with self.assertRaises(urllib.error.HTTPError) as redir:
                opener.open(f"http://127.0.0.1:{started['port']}/runs/{session_id}/?mode=issues&round=round_02", timeout=5)
            self.assertEqual(redir.exception.code, 302)
            loc = redir.exception.headers.get("Location") or ""
            self.assertIn(f"/runs/{session_id}/g/{gen['generation_id']}/index.html?mode=issues&round=round_02", loc)
            redir.exception.close()
        finally:
            stopped = report_builder_mod.stop_server(runs_root, state_file=state_file)

        with self.subTest("resource warnings"):
            self.assertEqual([str(w.message) for w in caught if w.category is ResourceWarning], [])
        with self.subTest("shutdown"):
            self.assertTrue(stopped["stopped"], stopped)
        with self.assertRaises(ChildProcessError, msg="The stopped report hub was still a child process"):
            os.waitpid(started["pid"], os.WNOHANG)

    def test_dagre_layout_avoids_node_intersections_preserves_entry_screen_and_embeds_license(self) -> None:
        import json
        import re
        from _autorefine.report import GraphTopologyBuilder, render_offline_html

        # 1. A real screen named 'entry' must NOT collapse into the permanent virtual entry root.
        tmp = make_temp_dir(self)
        sb = SessionBuilder(tmp)
        sdir = sb.paired_session("entry_collision")
        raw_map = {
            "schema_version": 3,
            "entry_node_id": "entry",
            "nodes": [
                {"id": "entry", "kind": "entry"},
                {"id": "s_entry", "kind": "state", "screen": "entry", "title": "Entry Screen", "environment": {}},
            ],
            "edges": [
                {"id": "e0", "kind": "launch", "from": "entry", "to": "s_entry", "status": "passed"},
            ],
        }
        write_json(os.path.join(sdir, "exploration_map.json"), raw_map)
        rep = build_report(session_dir=sdir)
        model_match = re.search(r"const MODEL = (\{.*?\});\n", read_text(rep["index_html"]))
        self.assertIsNotNone(model_match)
        assert model_match is not None
        built_model = json.loads(model_match.group(1).replace("<\\/", "</"))
        self.assertEqual(len(built_model["screens"]), 2, f"Real screen 'entry' collapsed into virtual root: {built_model['screens']}")
        self.assertEqual(built_model["paths"][0]["entry_screen"], GraphTopologyBuilder.VIRTUAL_ROOT_SCREEN_ID)
        self.assertEqual(built_model["paths"][0]["focus_screen"], "entry")
        self.assertEqual(built_model["graph_topology"]["edges"][0]["edge_kind"], "transition")

        # 2. Skip-layer graph c -> g must NOT pass through unrelated node f, and HTML must include MIT license notice.
        screens = [{"screen_id": s, "title": s.upper()} for s in ("entry", "a", "b", "c", "d", "e", "f", "g")]
        raw_links = [
            ("entry", "a"), ("a", "b"), ("b", "c"), ("c", "d"), ("d", "e"),
            ("a", "f"), ("f", "e"), ("a", "g"), ("g", "e"), ("c", "g"),
        ]
        paths = [
            {
                "path_id": f"p_{u}_{v}", "title": f"{u}->{v}", "entry_screen": u, "focus_screen": v,
                "steps": [{"from_screen": u, "to_screen": v, "action": f"{u}->{v}"}], "defects": [],
            }
            for u, v in raw_links
        ]
        topo_skip = GraphTopologyBuilder.build_topology(screens, paths, root_screen="entry")
        html_doc = render_offline_html(
            {
                "session_id": "skip-dagre", "app_name": "SkipDemo", "platform": "macOS",
                "root_screen": "entry", "screens": screens, "paths": paths, "rounds": [],
                "graph_topology": topo_skip,
                "stats": {"screens_total": len(screens), "paths_total": len(paths), "paths_passed": len(paths), "defects_total": 0, "defects_fixed": 0},
            }
        )
        self.assertIn("Copyright (c) 2012-2014 Chris Pettitt", html_doc)
        self.assertIn("Permission is hereby granted, free of charge", html_doc)

        script_blocks = re.findall(r"<script>\s*([\s\S]*?)\s*</script>", html_doc)
        dagre_block, report_block = script_blocks[-2], script_blocks[-1]
        node_check = r"""
const vm = require('vm');
const payload = JSON.parse(process.argv[1]);
const startIdx = payload.report.indexOf('function computeDagreLayout');
const endIdx = payload.report.indexOf('function esc(');
const helpers = payload.report.slice(startIdx, endIdx);
const ctx = { structuredClone: globalThis.structuredClone, Math, Number, String, Array, Map, Object, Set };
vm.runInNewContext(payload.dagre + '\n' + helpers + '\nglobalThis.__compute = computeDagreLayout;', ctx);
const layout = ctx.__compute(payload.topology);

function segIntersectsBox(p1, p2, box) {
  const [x1, y1] = p1, [x2, y2] = p2;
  const rx1 = box.x + 1, ry1 = box.y + 1, rx2 = box.x + box.w - 1, ry2 = box.y + box.h - 1;
  let t0 = 0, t1 = 1;
  const dx = x2 - x1, dy = y2 - y1;
  const checks = [[-dx, x1 - rx1], [dx, rx2 - x1], [-dy, y1 - ry1], [dy, ry2 - y1]];
  for (const [p, q] of checks) {
    if (Math.abs(p) < 1e-9) {
      if (q < 0) return false;
    } else {
      const r = q / p;
      if (p < 0) { if (r > t1) return false; if (r > t0) t0 = r; }
      else { if (r < t0) return false; if (r < t1) t1 = r; }
    }
  }
  return t0 <= t1;
}

const hits = [];
for (const edge of layout.edges) {
  if (edge.edge_kind === 'self_loop') continue;
  for (let i = 0; i < edge.points.length - 1; i++) {
    for (const node of layout.nodes) {
      if (node.screen_id === edge.from || node.screen_id === edge.to) continue;
      if (segIntersectsBox(edge.points[i], edge.points[i + 1], node)) {
        hits.push({ edge: edge.from + '->' + edge.to, node: node.screen_id, seg: [edge.points[i], edge.points[i + 1]] });
      }
    }
  }
}
process.stdout.write(JSON.stringify({ hits }));
"""
        proc = subprocess.run(
            ["node", "-e", node_check, json.dumps({"dagre": dagre_block, "report": report_block, "topology": topo_skip})],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        hits = json.loads(proc.stdout)["hits"]
        self.assertEqual(hits, [], f"Dagre edge routes intersected unrelated nodes: {hits}")

    def test_ensure_server_does_not_terminate_unverified_pid_and_dagre_separates_reciprocal_edges_and_large_chains(self) -> None:
        import json
        import re
        from _autorefine.report import GraphTopologyBuilder, ReportHubServer, render_offline_html

        # 1. NEW-02 / M-07: stale server.json with live unrelated PID must NEVER be signaled with SIGTERM/SIGKILL.
        tmp = make_temp_dir(self)
        runs_root = os.path.join(tmp, "runs")
        os.makedirs(runs_root, exist_ok=True)
        state_file = os.path.join(tmp, "server.json")
        unrelated_pid = 999999
        write_json(state_file, {"pid": unrelated_pid, "port": 49999, "runs_root": os.path.realpath(runs_root)})

        signaled_pids: list[int] = []
        srv = ReportHubServer(runs_root, host="127.0.0.1", port=0, state_file=state_file)
        with (
            mock.patch.object(ReportHubServer, "is_pid_alive", side_effect=lambda p: p == unrelated_pid),
            mock.patch.object(ReportHubServer, "probe_health", return_value=None),
            mock.patch.object(os, "kill", side_effect=lambda p, _s: signaled_pids.append(p)),
            mock.patch.object(
                subprocess, "run",
                return_value=subprocess.CompletedProcess(["ps"], 0, stdout="/usr/bin/unrelated_daemon\n", stderr=""),
            ),
            mock.patch.object(subprocess, "Popen", side_effect=RuntimeError("stop-before-spawn")),
        ):
            with self.assertRaises(RuntimeError):
                srv.ensure_running(wait_timeout=0.1)

        self.assertEqual(
            signaled_pids,
            [],
            f"ensure_running signaled unverified unrelated PID(s): {signaled_pids}",
        )

        # 2. Large 1,100-node connected chain must build iteratively without recursion or direct_entry bridges.
        chain_screens = [{"screen_id": "entry", "title": "Entry"}] + [
            {"screen_id": f"n_{i}", "title": f"N {i}"} for i in range(1100)
        ]
        chain_paths = [
            {
                "path_id": "p_launch", "title": "launch", "entry_screen": "entry", "focus_screen": "n_0",
                "steps": [{"from_screen": "entry", "to_screen": "n_0", "action": "launch"}], "defects": [],
            },
            *[
                {
                    "path_id": f"p_{i}", "title": f"{i}", "entry_screen": f"n_{i}", "focus_screen": f"n_{i + 1}",
                    "steps": [{"from_screen": f"n_{i}", "to_screen": f"n_{i + 1}", "action": "next"}], "defects": [],
                }
                for i in range(1099)
            ],
        ]
        chain_topo = GraphTopologyBuilder.build_topology(chain_screens, chain_paths, root_screen="entry")
        self.assertEqual(len(chain_topo["nodes"]), 1101)
        self.assertEqual(len(chain_topo["edges"]), 1100)
        self.assertFalse([e for e in chain_topo["edges"] if e["edge_kind"] == "direct_entry"])

        # 3. NEW-04: reciprocal transitions b -> d and d -> b must NOT collapse onto reversed-identical points.
        rec_screens = [{"screen_id": s, "title": s.upper()} for s in ("root", "a", "b", "c", "d", "e", "f")]
        rec_links = [
            ("root", "a"), ("a", "b"), ("a", "c"), ("b", "d"), ("a", "e"), ("e", "f"),
            ("a", "d"), ("c", "d"), ("b", "a"), ("e", "d"), ("d", "f"), ("d", "b"),
        ]
        rec_paths = [
            {
                "path_id": f"r_{u}_{v}", "title": f"{u}->{v}", "entry_screen": u, "focus_screen": v,
                "steps": [{"from_screen": u, "to_screen": v, "action": f"{u}->{v}"}], "defects": [],
            }
            for u, v in rec_links
        ]
        rec_topo = GraphTopologyBuilder.build_topology(rec_screens, rec_paths, root_screen="root")
        html_doc = render_offline_html(
            {
                "session_id": "rec-dagre", "app_name": "RecDemo", "platform": "macOS",
                "root_screen": "root", "screens": rec_screens, "paths": rec_paths, "rounds": [],
                "graph_topology": rec_topo,
                "stats": {"screens_total": len(rec_screens), "paths_total": len(rec_paths), "paths_passed": len(rec_paths), "defects_total": 0, "defects_fixed": 0},
            }
        )
        script_blocks = re.findall(r"<script>\s*([\s\S]*?)\s*</script>", html_doc)
        dagre_block, report_block = script_blocks[-2], script_blocks[-1]
        node_rec = r"""
const vm = require('vm');
const payload = JSON.parse(process.argv[1]);
const startIdx = payload.report.indexOf('function computeDagreLayout');
const endIdx = payload.report.indexOf('function esc(');
const helpers = payload.report.slice(startIdx, endIdx);
const ctx = { structuredClone: globalThis.structuredClone, Math, Number, String, Array, Map, Object, Set };
vm.runInNewContext(payload.dagre + '\n' + helpers + '\nglobalThis.__compute = computeDagreLayout;', ctx);
const layout = ctx.__compute(payload.topology);
const bd = layout.edges.find(e => e.from === 'b' && e.to === 'd');
const db = layout.edges.find(e => e.from === 'd' && e.to === 'b');
process.stdout.write(JSON.stringify({ bd: bd ? bd.points : null, db: db ? db.points : null }));
"""
        proc = subprocess.run(
            ["node", "-e", node_rec, json.dumps({"dagre": dagre_block, "report": report_block, "topology": rec_topo})],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertNotEqual(
            res["bd"],
            list(reversed(res["db"])),
            f"Reciprocal edges b->d and d->b collapsed onto identical geometry: {res}",
        )

    def test_server_ownership_requires_exact_runs_root_preserves_unverified_state_and_confirms_shutdown(self) -> None:
        import sys
        from _autorefine.report import ReportHubServer

        tmp = make_temp_dir(self)
        runs_root = os.path.join(tmp, "runs")
        other_root = os.path.join(tmp, "runs-archive")
        os.makedirs(runs_root, exist_ok=True)
        os.makedirs(other_root, exist_ok=True)
        state_file = os.path.join(tmp, "server.json")
        other_pid = 888888
        write_json(state_file, {"pid": other_pid, "port": 49998, "runs_root": os.path.realpath(runs_root)})

        # 1. Another project's server whose --runs-root has runs_root as a prefix (/runs vs /runs-archive or '/runs archive')
        #    must NEVER be signaled, and its state file must NOT be deleted when startup fails (even if child unlinks it).
        signaled: list[tuple[int, int]] = []
        srv = ReportHubServer(runs_root, host="127.0.0.1", port=0, state_file=state_file)
        for bad_cmd in (
            f"{sys.executable} /opt/autorefine.py report serve --runs-root {os.path.realpath(other_root)}\n",
            f"{sys.executable} /opt/autorefine.py report serve --runs-root {os.path.realpath(runs_root)} archive --state-file {state_file} archive\n",
        ):
            with (
                mock.patch.object(ReportHubServer, "is_pid_alive", side_effect=lambda p: p == other_pid),
                mock.patch.object(ReportHubServer, "probe_health", return_value=None),
                mock.patch.object(os, "kill", side_effect=lambda p, s: signaled.append((p, s))),
                mock.patch.object(
                    subprocess, "run",
                    return_value=subprocess.CompletedProcess(["ps"], 0, stdout=bad_cmd, stderr=""),
                ),
                mock.patch.object(subprocess, "Popen", side_effect=RuntimeError("simulated spawn failure")),
            ):
                with self.assertRaises(RuntimeError):
                    srv.ensure_running(wait_timeout=0.1)

        self.assertEqual(signaled, [], f"Prefix-matched another project's server and signaled it: {signaled}")
        self.assertTrue(
            os.path.isfile(state_file),
            "Failed replacement startup deleted state_file for an unverified live PID",
        )

        # Even if a failed replacement child overwrites and then unlinks state_file on exit, prior unverified state must be restored.
        class _UnlinkingChild:
            pid = 77777

            def __init__(self, *args: object, **kwargs: object) -> None:
                write_json(state_file, {"pid": self.pid, "port": 49997, "runs_root": os.path.realpath(runs_root)})

            def poll(self) -> None:
                return None

            def terminate(self) -> None:
                if os.path.isfile(state_file):
                    os.unlink(state_file)

            def wait(self, **_kw: object) -> int:
                return 0

        with (
            mock.patch.object(ReportHubServer, "is_pid_alive", return_value=True),
            mock.patch.object(ReportHubServer, "_verify_owned_process", return_value=False),
            mock.patch.object(ReportHubServer, "probe_health", return_value=None),
            mock.patch.object(subprocess, "Popen", _UnlinkingChild),
        ):
            with self.assertRaises(RuntimeError):
                srv.ensure_running(wait_timeout=0.01)
        self.assertTrue(os.path.isfile(state_file), "Child exit unlink wiped unverified prior server state_file")
        self.assertEqual(read_json(state_file)["pid"], other_pid)

        # 2. Health-verified owned server that stays alive after SIGKILL must NOT discard state_file or claim stopped=True.
        with (
            mock.patch.object(ReportHubServer, "is_pid_alive", return_value=True),
            mock.patch.object(ReportHubServer, "_verify_owned_process", return_value=True),
            mock.patch.object(os, "kill", return_value=None),
        ):
            stop_res = srv.stop(timeout=0.05)
        self.assertFalse(stop_res["stopped"], "stop() reported stopped=True while owned process remained alive")
        self.assertEqual(stop_res["reason"], "terminate_failed")
        self.assertTrue(os.path.isfile(state_file), "stop() unlinked state_file without confirming process exit")

        # 3. Unresponsive PID (no /__health) must NEVER be classified as owned.
        self.assertFalse(
            ReportHubServer._verify_owned_process(other_pid, None, runs_root, expected_state_file=state_file)
        )

        # 4. If a replacement server updates state_file while old PID exits, stop() must preserve replacement state_file.
        replacement_pid = 999111
        alive_checks = {"count": 0}

        def _alive_then_replaced(pid: int) -> bool:
            if pid != other_pid:
                return True
            alive_checks["count"] += 1
            if alive_checks["count"] == 1:
                return True
            write_json(state_file, {"pid": replacement_pid, "port": 50001, "runs_root": os.path.realpath(runs_root)})
            return False

        with (
            mock.patch.object(ReportHubServer, "is_pid_alive", side_effect=_alive_then_replaced),
            mock.patch.object(ReportHubServer, "_verify_owned_process", return_value=True),
            mock.patch.object(os, "kill", return_value=None),
        ):
            stop_replaced = srv.stop(timeout=0.05)
        self.assertTrue(stop_replaced["stopped"])
        self.assertTrue(os.path.isfile(state_file), "stop() deleted replacement server's state_file")
        self.assertEqual(read_json(state_file)["pid"], replacement_pid)


if __name__ == "__main__":
    unittest.main()
