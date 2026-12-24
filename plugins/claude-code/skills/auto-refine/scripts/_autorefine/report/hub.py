"""Per-project HTTP Byte-Range report server, session discovery, handler, and background daemon (Layer 4)."""

from __future__ import annotations

import datetime as dt
import html
import http.server
import json
import mimetypes
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from contextlib import suppress
from typing import Any

from _autorefine.common import assert_within_real_root, save_json, utc_now_iso
from _autorefine.report.builder import (
    _extract_run_tokens,
    _load_json_safe,
    _parse_iso_utc,
    _read_template,
    resolve_published_report_dir,
)

DEFAULT_HOST = "0.0.0.0"
PORT_RANGE_START = 41000
PORT_RANGE_SPAN = 8000
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9.+_-]+$")
CHUNK_SIZE = 64 * 1024
_CONN_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError)

EXTRA_MIME_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/x-m4v", ".mov": "video/quicktime", ".webm": "video/webm",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8", ".txt": "text/plain; charset=utf-8",
}
NO_STORE_EXTENSIONS = {".html", ".htm", ".json"}


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _bind_tcp(host: str, port: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return int(sock.getsockname()[1])


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP Range header (`bytes=start-end`). Returns None if invalid."""
    if not range_header or file_size <= 0:
        return None
    header = range_header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_str, end_str = (part.strip() for part in spec.split("-", 1))
    try:
        if start_str == "":
            suffix = int(end_str)
            return (max(0, file_size - suffix), file_size - 1) if suffix > 0 else None
        start = int(start_str)
        end = int(end_str) if end_str != "" else file_size - 1
    except ValueError:
        return None
    return (start, min(end, file_size - 1)) if (0 <= start < file_size and end >= start) else None


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class SessionDiscovery:
    """Discovers session reports under `runs_root`, infers legacy round stats, and renders the Hub UI."""

    def __init__(self, runs_root: str) -> None:
        self.runs_root = os.path.abspath(runs_root)

    @classmethod
    def _infer_legacy_round_stats(
        cls, emap: dict[str, Any], state: dict[str, Any], defects: list[dict[str, Any]]
    ) -> tuple[int, int]:
        round_order: list[str] = []
        round_runs: dict[str, set[str]] = {}
        round_dts: list[tuple[str, dt.datetime]] = []
        refined_ids: set[str] = set()

        for source in (state.get("rounds"), emap.get("rounds")):
            for entry in (source if isinstance(source, list) else ()):
                if not isinstance(entry, dict):
                    continue
                rid = str(entry.get("round_id") or "").strip()
                if not rid:
                    continue
                if rid not in round_order:
                    round_order.append(rid)
                frames = entry.get("audited_frames") if isinstance(entry.get("audited_frames"), list) else []
                round_runs.setdefault(rid, set()).update(_extract_run_tokens(entry.get("run_dir"), *frames))
                rdt = _parse_iso_utc(entry.get("recorded_at"))
                if rdt is not None and not any(existing == rid for existing, _ in round_dts):
                    round_dts.append((rid, rdt))
                if isinstance(entry.get("defect_ids"), list) and entry["defect_ids"]:
                    refined_ids.add(rid)

        round_dts.sort(key=lambda item: item[1])
        unmatched = 0
        for defect in defects:
            drid = str(defect.get("round_id") or "").strip()
            if drid:
                if drid not in round_order:
                    round_order.append(drid)
                refined_ids.add(drid)
                continue

            evidence_fields = [
                (defect.get(sk) or {}).get(f)
                for sk in ("after", "before") if isinstance(defect.get(sk), dict)
                for f in ("frame", "video", "run_dir")
            ]
            ev_toks = set(_extract_run_tokens(*evidence_fields))
            matched = next((rid for rid in round_order if ev_toks & round_runs.get(rid, set())), None)
            if not matched and round_dts:
                ddt = _parse_iso_utc(defect.get("updated_at") or defect.get("created_at"))
                if ddt is not None:
                    tol = dt.timedelta(seconds=15)
                    matched = next((rid for rid, rdt in round_dts if ddt <= rdt + tol), round_dts[-1][0])
            if matched:
                refined_ids.add(matched)
            else:
                unmatched += 1

        total = len(round_order)
        if not total:
            return (0, 0)
        if refined_ids:
            refined = len(refined_ids)
        elif unmatched > 0:
            refined = min(total, unmatched)
        else:
            refined = 0
        return (total, min(total, refined))

    @classmethod
    def _format_run_timestamp(cls, iso_str: str) -> str:
        raw = str(iso_str or "").strip()
        if not raw:
            return "Unknown time"
        match = re.match(
            r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2})?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", raw
        )
        if not match:
            return raw
        tz = match.group(3) or ""
        if tz == "Z":
            tz_suffix = " UTC"
        elif tz:
            tz_suffix = f" {tz}"
        else:
            tz_suffix = ""
        return f"{match.group(1)} {match.group(2)}{tz_suffix}"

    @classmethod
    def _resolve_project_name(cls, abs_root: str) -> str:
        project_name = os.path.basename(os.path.dirname(abs_root))
        if project_name in (".auto-refine", "", "/"):
            return os.path.basename(os.path.dirname(os.path.dirname(abs_root))) or "Auto Refine"
        if os.path.basename(abs_root) != "runs":
            return os.path.basename(abs_root) or project_name
        return project_name

    @classmethod
    def _render_run_row(cls, run: dict[str, Any], *, is_latest: bool, multiple_apps: bool) -> str:
        st = run["stats"]
        pct = round((st["paths_passed"] / st["paths_total"]) * 100) if st["paths_total"] > 0 else 0
        all_done = (
            st["paths_total"] > 0
            and st["paths_passed"] == st["paths_total"]
            and st["defects_fixed"] == st["defects_total"]
        )
        ts_raw = run.get("updated_at") or run.get("created_at") or ""
        ts_fmt = cls._format_run_timestamp(ts_raw)
        if multiple_apps:
            primary_label = run["app_name"]
        elif ts_raw:
            primary_label = ts_fmt
        else:
            primary_label = run["folder_id"]

        r_tot, r_ref = int(st.get("rounds_total") or 0), int(st.get("rounds_refined") or 0)
        if r_tot > 0:
            round_word = "round" if r_tot == 1 else "rounds"
            refined_part = f" &middot; {r_ref} refined" if r_ref > 0 else ""
            rounds_tag = f'<span class="row-tag row-tag-rounds">{r_tot} {round_word}{refined_part}</span>'
        else:
            rounds_tag = ""

        meta_items = [f'<span class="mono">{html.escape(run["folder_id"])}</span>']
        if run.get("platform"):
            meta_items.append(f'<span>{html.escape(run["platform"])}</span>')
        meta_items.extend([
            f'<span>{st["defects_static"]} static, {st["defects_motion"]} motion</span>',
            f'<span>{st["screens_total"]} screens</span>',
        ])
        if multiple_apps and ts_raw:
            meta_items.append(f"<span>{html.escape(ts_fmt)}</span>")

        search_blob = " ".join(
            [run["session_id"], run["folder_id"], run["app_name"], run.get("platform", ""), ts_raw, ts_fmt]
        ).lower()
        latest_tag = '<span class="row-tag">Latest</span>' if is_latest else ""
        meta_html = '<span class="meta-sep">&middot;</span>'.join(meta_items)
        status_cls = "passed" if all_done else "in_progress"
        return (
            f'<a class="run-row" href="{html.escape(run["url_path"])}" '
            f'data-session-id="{html.escape(run["folder_id"])}" data-search="{html.escape(search_blob)}">'
            f'<div class="run-row-top"><div class="run-row-title-group">'
            f'<span class="status-dot {status_cls}" aria-hidden="true"></span>'
            f'<span class="run-row-title">{html.escape(primary_label)}</span>{latest_tag}{rounds_tag}</div>'
            f'<div class="run-row-right"><span class="run-row-metrics">'
            f'{st["paths_passed"]}/{st["paths_total"]} paths &middot; {st["defects_fixed"]}/{st["defects_total"]} fixed</span>'
            f'<span class="run-row-arrow" aria-hidden="true">&rarr;</span></div></div>'
            f'<div class="meta-row run-row-meta">{meta_html}</div>'
            f'<div class="progress-bar"><div class="progress-fill" style="width:{pct}%"></div></div></a>'
        )

    def discover(self) -> list[dict[str, Any]]:
        """Discover all auto-refine runs with reports under `self.runs_root`, newest-first."""
        abs_runs = os.path.realpath(self.runs_root)
        try:
            entries = os.listdir(abs_runs) if os.path.isdir(abs_runs) else []
        except OSError:
            return []

        candidates: list[tuple[str, str, str]] = []
        root_active = resolve_published_report_dir(os.path.join(abs_runs, "report"))
        if os.path.isfile(os.path.join(root_active, "index.html")):
            candidates.append((os.path.basename(abs_runs), abs_runs, root_active))
        for name in entries:
            if not name or name.startswith(".") or not SESSION_ID_RE.match(name):
                continue
            sdir = os.path.join(abs_runs, name)
            if os.path.isdir(sdir):
                active_report_dir = resolve_published_report_dir(os.path.join(sdir, "report"))
                if os.path.isfile(os.path.join(active_report_dir, "index.html")):
                    candidates.append((name, sdir, active_report_dir))

        discovered: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for folder_id, sdir, active_report_dir in candidates:
            if folder_id in seen_ids:
                continue
            seen_ids.add(folder_id)

            manifest = _load_json_safe(os.path.join(active_report_dir, "manifest.json"))
            emap = _load_json_safe(os.path.join(sdir, "exploration_map.json"))
            brief = _load_json_safe(os.path.join(sdir, "brief.json"))
            defects_doc = _load_json_safe(os.path.join(sdir, "defects.json"))
            state = _load_json_safe(os.path.join(sdir, "state.json"))
            try:
                index_mtime = os.path.getmtime(os.path.join(active_report_dir, "index.html"))
            except OSError:
                index_mtime = 0.0

            stats = manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {}
            updated_at = str(
                emap.get("updated_at") or manifest.get("updated_at")
                or emap.get("created_at") or state.get("updated_at") or ""
            )
            created_at = str(emap.get("created_at") or manifest.get("created_at") or state.get("created_at") or updated_at)
            edges = [e for e in (emap.get("edges") or []) if isinstance(e, dict)]
            defects = [d for d in (defects_doc.get("defects") or []) if isinstance(d, dict)]
            screens_len = len({
                str(n.get("screen") or "") for n in (emap.get("nodes") or [])
                if isinstance(n, dict) and n.get("kind") == "state" and n.get("screen")
            })
            if "rounds_total" in stats:
                r_tot, r_ref = int(stats.get("rounds_total") or 0), int(stats.get("rounds_refined") or 0)
            else:
                r_tot, r_ref = self._infer_legacy_round_stats(emap, state, defects)

            dest = brief.get("destination") if isinstance(brief.get("destination"), dict) else {}
            q_folder = urllib.parse.quote(folder_id, safe="+-_.")
            discovered.append({
                "folder_id": folder_id, "session_id": str(manifest.get("session_id") or folder_id),
                "app_name": str(dest.get("name") or dest.get("target") or state.get("app_name") or "Auto Refine"),
                "platform": str(dest.get("platform") or state.get("platform") or ""),
                "created_at": created_at, "updated_at": updated_at,
                "url_path": f"/runs/{q_folder}/", "session_url_path": f"/sessions/{q_folder}/",
                "stats": {
                    "screens_total": int(stats.get("screens_total", screens_len) or 0),
                    "paths_total": int(stats.get("paths_total", len(edges)) or 0),
                    "paths_passed": int(stats.get("paths_passed", sum(1 for e in edges if e.get("status") == "passed")) or 0),
                    "defects_total": int(stats.get("defects_total", len(defects)) or 0),
                    "defects_fixed": int(stats.get("defects_fixed", sum(1 for d in defects if d.get("status") == "fixed")) or 0),
                    "defects_static": int(stats.get("defects_static", sum(1 for d in defects if (d.get("category") or "static") == "static")) or 0),
                    "defects_motion": int(stats.get("defects_motion", sum(1 for d in defects if d.get("category") == "motion")) or 0),
                    "rounds_total": r_tot, "rounds_refined": r_ref,
                    "packaged_media_files": int(stats.get("packaged_media_files", 0) or 0),
                },
                "_sort_key": (updated_at or created_at or "", index_mtime, folder_id),
            })

        discovered.sort(key=lambda item: item["_sort_key"], reverse=True)
        for item in discovered:
            item.pop("_sort_key", None)
        return discovered

    def render_html(self, runs: list[dict[str, Any]] | None = None) -> str:
        """Render Project Sessions Hub page using static `templates/hub.{html,css,js}`."""
        run_list = self.discover() if runs is None else runs
        project_name = self._resolve_project_name(self.runs_root)

        primary_app = next((r["app_name"] for r in run_list if r.get("app_name")), None)
        heading_title = f"{primary_app} Sessions" if (primary_app and primary_app != "Auto Refine") else f"{project_name} Sessions"

        multiple_apps = len({r["app_name"] for r in run_list if r.get("app_name")}) > 1
        platforms = list(dict.fromkeys(str(r.get("platform") or "").strip() for r in run_list if str(r.get("platform") or "").strip()))
        total_rounds = sum(int((r.get("stats") or {}).get("rounds_total") or 0) for r in run_list)

        session_word = "session" if len(run_list) == 1 else "sessions"
        hero_parts = [f"<span>{len(run_list)} {session_word}</span>"]
        if total_rounds > 0:
            round_word = "round" if total_rounds == 1 else "rounds"
            hero_parts.append(f'<span class="meta-sep">&middot;</span><span>{total_rounds} {round_word}</span>')
        if platforms:
            hero_parts.append(f'<span class="meta-sep">&middot;</span><span>{html.escape(", ".join(platforms))}</span>')

        rows_html = [
            self._render_run_row(run, is_latest=(idx == 0), multiple_apps=multiple_apps)
            for idx, run in enumerate(run_list)
        ]
        if rows_html:
            rows_markup = f'<div id="runs-list" class="runs-list" aria-label="Session Catalog List">\n{"".join(rows_html)}\n</div>'
        else:
            rows_markup = (
                '<div class="empty-state"><div class="empty-title">No session reports yet</div>'
                '<p class="empty-sub">Run <code class="mono">build_report.py --session-dir ...</code> or finish an '
                '<code class="mono">/auto-refine</code> session to populate historical sessions here.</p></div>'
            )

        if len(run_list) > 1:
            search_bar = (
                '<div class="filter-bar"><input id="run-filter" class="filter-input" type="search" '
                'placeholder="Filter by session ID, app, or platform..." autocomplete="off" />'
                f'<span id="run-count" class="filter-count">{len(run_list)} sessions</span></div>'
            )
        else:
            search_bar = ""

        replacements = (
            ("/*__HUB_CSS__*/", _read_template("hub.css")),
            ("/*__HUB_JS__*/", _read_template("hub.js")),
            ("{{HERO_META_HTML}}", "".join(hero_parts)),
            ("{{LATEST_CTA}}", '<a class="btn" href="/latest">Latest Session &rarr;</a>' if run_list else ""),
            ("{{SEARCH_BAR_MARKUP}}", search_bar),
            ("{{ROWS_MARKUP}}", rows_markup),
            ("{{RUNS_ROOT_ESCAPED}}", html.escape(self.runs_root)),
        )
        tpl = _read_template("hub.html")
        for token, value in replacements:
            tpl = tpl.replace(token, value, 1)
        return tpl.replace("{{HEADING_TITLE_ESCAPED}}", html.escape(heading_title))


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Multi-threaded HTTP server with address reuse and daemon worker threads."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self, server_address: tuple[str, int], RequestHandlerClass: Any, *, runs_root: str, state_file: str
    ) -> None:
        self.runs_root = os.path.realpath(runs_root)
        self.state_file = os.path.abspath(state_file)
        super().__init__(server_address, RequestHandlerClass)


class RangeHTTPRequestHandler(http.server.BaseHTTPRequestHandler):
    """HTTP/1.1 handler serving the Hub UI, session APIs, and Byte-Range report assets."""

    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def handle(self) -> None:
        try:
            super().handle()
        except _CONN_ERRORS:
            self.close_connection = True

    def _write_head(
        self, status: int, content_type: str, length: int, extra_headers: dict[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _send_bytes(
        self, status: int, content_type: str, body: bytes,
        *, head_only: bool = False, no_store: bool = True, extra_headers: dict[str, str] | None = None,
    ) -> None:
        headers = dict(extra_headers or {})
        if no_store and "Cache-Control" not in headers:
            headers["Cache-Control"] = "no-store"
        try:
            self._write_head(status, content_type, len(body), headers)
            if not head_only and body:
                self.wfile.write(body)
        except _CONN_ERRORS:
            self.close_connection = True

    def _send_json(self, status: int, payload: Any, *, head_only: bool = False) -> None:
        body = json.dumps(payload, indent=2).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body, head_only=head_only)

    def _serve_file_with_ranges(self, file_path: str, *, head_only: bool = False) -> None:
        try:
            fh = open(file_path, "rb")
        except OSError:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
            return

        with fh:
            try:
                st = os.fstat(fh.fileno())
            except OSError:
                self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
                return

            file_size = st.st_size
            ext = os.path.splitext(file_path)[1].lower()
            content_type = EXTRA_MIME_TYPES.get(ext) or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
            etag, last_modified = f'"{st.st_mtime_ns:x}-{file_size:x}"', self.date_time_string(st.st_mtime)
            headers = {
                "Accept-Ranges": "bytes", "ETag": etag, "Last-Modified": last_modified,
                "Cache-Control": "no-store" if ext in NO_STORE_EXTENSIONS else "public, max-age=60",
            }

            range_header, if_range = self.headers.get("Range"), self.headers.get("If-Range")
            if range_header and if_range and if_range.strip() not in (etag, last_modified):
                range_header = None

            parsed: tuple[int, int] | None = None
            if range_header:
                parsed = parse_byte_range(range_header, file_size)
                if parsed is None:
                    self._send_bytes(
                        416, content_type, b"", head_only=True, no_store=False,
                        extra_headers={**headers, "Content-Range": f"bytes */{file_size}"},
                    )
                    return
                headers["Content-Range"] = f"bytes {parsed[0]}-{parsed[1]}/{file_size}"

            start = parsed[0] if parsed else 0
            length = (parsed[1] - parsed[0] + 1) if parsed else file_size
            try:
                self._write_head(206 if parsed else 200, content_type, length, headers)
                if head_only:
                    return
                if start:
                    fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except _CONN_ERRORS:
                self.close_connection = True

    def _resolve_run_asset(self, session_id: str, rel_subpath: str) -> tuple[int, str | None]:
        if "\x00" in session_id or "\x00" in rel_subpath:
            return (403, None)
        if session_id in (".", "..") or not SESSION_ID_RE.match(session_id):
            return (403, None)

        raw_parts = [part for part in rel_subpath.split("/") if part]
        if any(part in (".", "..") or "\\" in part for part in raw_parts):
            return (403, None)

        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        try:
            report_dir = assert_within_real_root(runs_root, os.path.join(runs_root, session_id, "report"))
        except ValueError:
            return (403, None)

        if not os.path.isdir(report_dir):
            if os.path.basename(runs_root) == session_id and os.path.isdir(os.path.join(runs_root, "report")):
                report_dir = os.path.realpath(os.path.join(runs_root, "report"))
            else:
                return (404, None)

        active_dir = resolve_published_report_dir(report_dir)
        candidate = os.path.join(active_dir, os.path.join(*raw_parts) if raw_parts else "index.html")
        if os.path.isdir(candidate):
            candidate = os.path.join(candidate, "index.html")
        try:
            real_target = assert_within_real_root(active_dir, candidate)
        except ValueError:
            return (403, None)
        return (200, real_target) if os.path.isfile(real_target) else (404, None)

    def _handle_request(self, *, head_only: bool = False) -> None:
        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        discovery = SessionDiscovery(runs_root)
        raw_path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path or "/")

        if raw_path == "/favicon.ico":
            self._send_bytes(204, "text/plain", b"", head_only=True, no_store=False)
            return

        if raw_path == "/__health":
            self._send_json(
                200,
                {
                    "ok": True, "pid": os.getpid(), "port": self.server.server_port,  # type: ignore[attr-defined]
                    "runs_root": runs_root, "run_count": len(discovery.discover()),
                },
                head_only=head_only,
            )
            return

        if raw_path in ("/api/runs", "/api/sessions"):
            runs = discovery.discover()
            self._send_json(
                200,
                {"runs_root": runs_root, "latest_session_id": runs[0]["folder_id"] if runs else None, "runs": runs, "sessions": runs},
                head_only=head_only,
            )
            return

        if raw_path in ("/", "/index.html"):
            self._send_bytes(200, "text/html; charset=utf-8", discovery.render_html().encode("utf-8"), head_only=head_only)
            return

        if raw_path in ("/latest", "/latest/"):
            runs = discovery.discover()
            if not runs:
                self._send_bytes(404, "text/plain; charset=utf-8", b"No auto-refine runs found", head_only=head_only)
                return
            loc = runs[0]["url_path"]
            self._send_bytes(
                302, "text/plain; charset=utf-8", f"Redirecting to {loc}\n".encode("utf-8"),
                head_only=head_only, extra_headers={"Location": loc},
            )
            return

        if raw_path.startswith("/runs/"):
            prefix = "/runs/"
        elif raw_path.startswith("/sessions/"):
            prefix = "/sessions/"
        else:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
            return

        tail = raw_path[len(prefix):]
        if "/" not in tail:
            if not tail or tail in (".", "..") or not SESSION_ID_RE.match(tail):
                self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden", head_only=head_only)
            else:
                loc = f"{prefix}{urllib.parse.quote(tail, safe='+-_.')}/"
                self._send_bytes(
                    301, "text/plain; charset=utf-8", f"Moved to {loc}\n".encode("utf-8"),
                    head_only=head_only, extra_headers={"Location": loc},
                )
            return

        session_id, rel_subpath = tail.split("/", 1)
        status, resolved = self._resolve_run_asset(session_id, rel_subpath)
        if status != 200 or not resolved:
            body = b"Forbidden" if status == 403 else b"Not Found"
            self._send_bytes(status, "text/plain; charset=utf-8", body, head_only=head_only)
            return
        self._serve_file_with_ranges(resolved, head_only=head_only)

    def do_GET(self) -> None:
        self._handle_request(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_request(head_only=True)


class ReportHubServer:
    """Manages port allocation, foreground serving, and background daemon lifecycle for a project's runs root."""

    def __init__(
        self, runs_root: str, *, host: str = DEFAULT_HOST, port: int | None = None, state_file: str | None = None
    ) -> None:
        self.runs_root = os.path.realpath(runs_root)
        self.host = host
        self.port = port
        self.state_file = os.path.abspath(state_file or self.default_state_path(self.runs_root))

    @classmethod
    def default_state_path(cls, runs_root: str) -> str:
        return os.path.abspath(os.path.join(os.path.abspath(runs_root), "..", "server.json"))

    @classmethod
    def default_log_path(cls, state_file: str) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(state_file)), "server.log")

    @classmethod
    def default_port_for(cls, runs_root: str) -> int:
        digest = zlib.crc32(os.path.realpath(runs_root).encode("utf-8")) & 0xFFFFFFFF
        return PORT_RANGE_START + (digest % PORT_RANGE_SPAN)

    @classmethod
    def is_pid_alive(cls, pid: int | None) -> bool:
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    @classmethod
    def _detect_lan_ips(cls) -> list[str]:
        ips: list[str] = []
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, suppress(OSError):
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        with suppress(OSError):
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if ip and not ip.startswith("127.") and ip not in ips:
                    ips.append(ip)
        return ips

    @classmethod
    def detect_lan_urls(cls, port: int, subpath: str = "/") -> list[str]:
        norm = "/" + subpath.lstrip("/") if subpath else "/"
        urls = [f"http://{ip}:{port}{norm}" for ip in cls._detect_lan_ips()]
        local_url = f"http://127.0.0.1:{port}{norm}"
        if local_url not in urls:
            urls.append(local_url)
        return urls

    @classmethod
    def _build_urls(cls, port: int, session_id: str | None = None) -> dict[str, Any]:
        lan_ips = cls._detect_lan_ips()
        primary = lan_ips[0] if lan_ips else "127.0.0.1"
        urls: dict[str, Any] = {
            "hub_url": f"http://{primary}:{port}/", "local_hub_url": f"http://127.0.0.1:{port}/",
            "latest_url": f"http://{primary}:{port}/latest", "lan_hub_urls": cls.detect_lan_urls(port, "/"),
        }
        if session_id:
            sp = f"/runs/{urllib.parse.quote(session_id, safe='+-_.')}/"
            urls["session_url"] = f"http://{primary}:{port}{sp}"
            urls["local_session_url"] = f"http://127.0.0.1:{port}{sp}"
            urls["lan_session_urls"] = cls.detect_lan_urls(port, sp)
        return urls

    @classmethod
    def probe_health(cls, host: str, port: int, runs_root: str, timeout: float = 0.6) -> dict[str, Any] | None:
        req = urllib.request.Request(f"http://{host}:{port}/__health", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                payload = json.loads(resp.read().decode("utf-8"))
        except (OSError, urllib.error.URLError, ValueError):
            return None

        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return None
        if os.path.realpath(str(payload.get("runs_root", ""))) != os.path.realpath(runs_root):
            return None
        return payload

    def _running_payload(
        self, pid: int, port: int, health: dict[str, Any],
        *, session_id: str | None = None, reused: bool | None = None, log_file: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "running": True, "pid": pid, "port": port, "runs_root": self.runs_root,
            "state_file": self.state_file, "run_count": health.get("run_count", 0),
            **self._build_urls(port, session_id=session_id),
        }
        if reused is not None:
            payload["reused"] = reused
        if log_file is not None:
            payload["log_file"] = log_file
        return payload

    def _probe_recorded(
        self, *, session_id: str | None = None, reused: bool | None = None, match_requested_port: bool = True
    ) -> dict[str, Any] | None:
        existing = _load_json_safe(self.state_file)
        if not existing:
            return None
        old_pid, old_port = existing.get("pid"), existing.get("port")
        if not isinstance(old_pid, int) or not isinstance(old_port, int) or not self.is_pid_alive(old_pid):
            return None
        if os.path.realpath(str(existing.get("runs_root") or "")) != self.runs_root:
            return None
        if match_requested_port and self.port is not None and self.port != old_port:
            return None
        health = self.probe_health("127.0.0.1", old_port, self.runs_root)
        if health is None:
            return None
        return self._running_payload(old_pid, old_port, health, session_id=session_id, reused=reused)

    def run_foreground(self) -> int:
        """Run the foreground HTTP server until SIGINT/SIGTERM."""
        os.makedirs(self.runs_root, exist_ok=True)
        bind_port = self.port if self.port is not None else self.default_port_for(self.runs_root)
        httpd = ThreadingHTTPServer(
            (self.host, bind_port), RangeHTTPRequestHandler, runs_root=self.runs_root, state_file=self.state_file
        )
        save_json(self.state_file, {
            "pid": os.getpid(), "host": self.host, "port": int(httpd.server_port),
            "runs_root": self.runs_root, "started_at": utc_now_iso(),
        })

        def _on_signal(_signum: int, _frame: Any) -> None:
            httpd._BaseServer__shutdown_request = True  # type: ignore[attr-defined]

        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)
        try:
            httpd.serve_forever(poll_interval=0.25)
        finally:
            httpd.server_close()
            if _load_json_safe(self.state_file).get("pid") == os.getpid():
                with suppress(OSError):
                    os.unlink(self.state_file)
        return 0

    def ensure_running(self, *, session_id: str | None = None, wait_timeout: float = 5.0) -> dict[str, Any]:
        """Ensure a single background streaming server is running for `self.runs_root`."""
        os.makedirs(self.runs_root, exist_ok=True)
        live = self._probe_recorded(session_id=session_id, reused=True, match_requested_port=True)
        if live is not None:
            return live

        probe_port = self.port if self.port is not None else self.default_port_for(self.runs_root)
        health = self.probe_health("127.0.0.1", probe_port, self.runs_root)
        if health is not None and isinstance(health.get("pid"), int):
            live_pid = int(health["pid"])
            save_json(self.state_file, {
                "pid": live_pid, "host": self.host, "port": probe_port,
                "runs_root": self.runs_root, "started_at": utc_now_iso(),
            })
            return self._running_payload(live_pid, probe_port, health, session_id=session_id, reused=True)

        chosen_port = probe_port
        if self.port is None:
            try:
                _bind_tcp(self.host, probe_port)
            except OSError:
                chosen_port = _bind_tcp(self.host, 0)

        with suppress(OSError):
            os.unlink(self.state_file)

        cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "serve_reports.py"))
        entrypoint = cli if os.path.isfile(cli) else os.path.abspath(__file__)
        log_path = self.default_log_path(self.state_file)
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "ab") as log_fh:
            proc = subprocess.Popen(
                [
                    sys.executable, "-B", entrypoint, "serve", "--runs-root", self.runs_root,
                    "--host", self.host, "--port", str(chosen_port), "--state-file", self.state_file,
                ],
                start_new_session=True, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT, close_fds=True,
            )

        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline and proc.poll() is None:
            cur_state = _load_json_safe(self.state_file)
            live_port = int(cur_state["port"]) if isinstance(cur_state.get("port"), int) else chosen_port
            if live_port > 0:
                live_health = self.probe_health("127.0.0.1", live_port, self.runs_root, timeout=0.35)
                if live_health is not None:
                    live_pid = int(live_health.get("pid") or proc.pid)
                    return self._running_payload(
                        live_pid, live_port, live_health, session_id=session_id, reused=False, log_file=log_path
                    )
            time.sleep(0.05)

        raise RuntimeError(
            f"Failed to start serve_reports.py on {self.host}:{chosen_port} within {wait_timeout}s; check {log_path}"
        )

    def status(self, *, session_id: str | None = None) -> dict[str, Any]:
        """Return status metadata for the per-project server."""
        live = self._probe_recorded(session_id=session_id, match_requested_port=False)
        if live is not None:
            return live
        return {
            "running": False, "pid": None, "port": None, "runs_root": self.runs_root,
            "state_file": self.state_file, "run_count": len(SessionDiscovery(self.runs_root).discover()),
        }

    def stop(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """Stop the per-project server recorded in `self.state_file`."""
        pid = _load_json_safe(self.state_file).get("pid")
        if not isinstance(pid, int):
            return {"stopped": False, "reason": "not_running", "state_file": self.state_file}
        if not self.is_pid_alive(pid):
            with suppress(OSError):
                os.unlink(self.state_file)
            return {"stopped": False, "reason": "stale_state_removed", "pid": pid, "state_file": self.state_file}

        with suppress(OSError):
            os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.is_pid_alive(pid):
            time.sleep(0.05)
        if self.is_pid_alive(pid):
            with suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        with suppress(OSError):
            os.unlink(self.state_file)
        return {"stopped": True, "pid": pid, "state_file": self.state_file}


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

ReusableThreadingHTTPServer = ThreadingHTTPServer
ReportHubHandler = RangeHTTPRequestHandler

default_state_path = ReportHubServer.default_state_path
default_log_path = ReportHubServer.default_log_path
default_port_for = ReportHubServer.default_port_for
is_pid_alive = ReportHubServer.is_pid_alive
detect_lan_urls = ReportHubServer.detect_lan_urls


def discover_runs(runs_root: str) -> list[dict[str, Any]]:
    return SessionDiscovery(runs_root).discover()


def render_hub_html(runs_root: str, runs: list[dict[str, Any]]) -> str:
    return SessionDiscovery(runs_root).render_html(runs)


def run_server(
    runs_root: str, *, host: str = DEFAULT_HOST, port: int | None = None, state_file: str | None = None
) -> int:
    return ReportHubServer(runs_root, host=host, port=port, state_file=state_file).run_foreground()


def ensure_server(
    runs_root: str, *, host: str = DEFAULT_HOST, port: int | None = None,
    state_file: str | None = None, session_id: str | None = None, wait_timeout: float = 5.0,
) -> dict[str, Any]:
    return ReportHubServer(runs_root, host=host, port=port, state_file=state_file).ensure_running(
        session_id=session_id, wait_timeout=wait_timeout
    )


def server_status(runs_root: str, *, state_file: str | None = None, session_id: str | None = None) -> dict[str, Any]:
    return ReportHubServer(runs_root, state_file=state_file).status(session_id=session_id)


def stop_server(runs_root: str, *, state_file: str | None = None, timeout: float = 3.0) -> dict[str, Any]:
    return ReportHubServer(runs_root, state_file=state_file).stop(timeout=timeout)
