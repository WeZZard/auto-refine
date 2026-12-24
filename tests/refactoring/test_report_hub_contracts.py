"""External CLI and HTTP characterization tests for report building and the streaming report hub."""

from __future__ import annotations

import os
import tempfile
import unittest
import urllib.error
import urllib.request

from tests.support.builders import SessionBuilder
from tests.support.files import read_json, read_text, write_text
from tests.support.processes import run_cli_json


class ReportAndHubContractTests(unittest.TestCase):
    def test_build_report_and_serve_reports_http_range_and_lifecycle(self) -> None:
        tmp = self.enterContext(tempfile.TemporaryDirectory())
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

            # 4. Byte-Range streaming returns 206 Partial Content
            req = urllib.request.Request(
                f"{base}/runs/{session_id}/media/sample.bin",
                headers={"Range": "bytes=4-13"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 206)
                self.assertEqual(resp.read(), b"456789abcd")
                self.assertEqual(resp.headers.get("Content-Range"), "bytes 4-13/36")

            # 5. Path traversal outside runs_root is rejected
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/runs/{session_id}/../../server.json", timeout=5)
            ctx.exception.close()
            self.assertIn(ctx.exception.code, (400, 403, 404))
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


if __name__ == "__main__":
    unittest.main()
