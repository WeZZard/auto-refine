"""Project Sessions Hub HTML renderer and Byte-Range streaming HTTP handler."""

from __future__ import annotations

import html
import http.server
import json
import mimetypes
import os
import socket
import socketserver
from typing import Any
import urllib.parse

from _autorefine.report.hub_discovery import SESSION_ID_RE, discover_runs, format_run_timestamp

TEMPLATES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "templates"))
CHUNK_SIZE = 64 * 1024

EXTRA_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/x-m4v",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}
NO_STORE_EXTENSIONS = {".html", ".htm", ".json"}


def render_hub_html(runs_root: str, runs: list[dict[str, Any]]) -> str:
    """Render Project Sessions Hub page using static `templates/hub.{html,css,js}`."""
    project_name = os.path.basename(os.path.dirname(os.path.abspath(runs_root)))
    if project_name in (".auto-refine", "", "/"):
        project_name = os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(runs_root)))) or "Auto Refine"
    elif os.path.basename(os.path.abspath(runs_root)) != "runs":
        project_name = os.path.basename(os.path.abspath(runs_root)) or project_name

    primary_app = next((r["app_name"] for r in runs if r.get("app_name")), None)
    heading_title = (
        f"{primary_app} Sessions" if primary_app and primary_app != "Auto Refine" else f"{project_name} Sessions"
    )
    multiple_apps = len({r["app_name"] for r in runs if r.get("app_name")}) > 1
    distinct_platforms: list[str] = []
    total_rounds = 0
    for r in runs:
        plat = str(r.get("platform") or "").strip()
        if plat and plat not in distinct_platforms:
            distinct_platforms.append(plat)
        total_rounds += int((r.get("stats") or {}).get("rounds_total") or 0)

    session_count_label = f"{len(runs)} session" if len(runs) == 1 else f"{len(runs)} sessions"
    hero_meta_parts = [f"<span>{html.escape(session_count_label)}</span>"]
    if total_rounds > 0:
        r_word = "round" if total_rounds == 1 else "rounds"
        hero_meta_parts.append(f'<span class="meta-sep">&middot;</span><span>{total_rounds} {r_word}</span>')
    if distinct_platforms:
        hero_meta_parts.append(
            f'<span class="meta-sep">&middot;</span><span>{html.escape(", ".join(distinct_platforms))}</span>'
        )
    hero_meta_html = "".join(hero_meta_parts)

    rows_html: list[str] = []
    for idx, run in enumerate(runs):
        st = run["stats"]
        pct = round((st["paths_passed"] / st["paths_total"]) * 100) if st["paths_total"] > 0 else 0
        all_done = (
            st["paths_total"] > 0
            and st["paths_passed"] == st["paths_total"]
            and st["defects_fixed"] == st["defects_total"]
        )
        dot_cls = "passed" if all_done else "in_progress"
        timestamp_raw = run.get("updated_at") or run.get("created_at") or ""
        timestamp_fmt = format_run_timestamp(timestamp_raw)

        primary_label = run["app_name"] if multiple_apps else (timestamp_fmt if timestamp_raw else run["folder_id"])
        show_ts_in_meta = multiple_apps
        latest_tag = '<span class="row-tag">Latest</span>' if idx == 0 else ""
        r_tot, r_ref = int(st.get("rounds_total") or 0), int(st.get("rounds_refined") or 0)
        if r_tot > 0:
            r_noun = "round" if r_tot == 1 else "rounds"
            round_label = f"{r_tot} {r_noun} &middot; {r_ref} refined" if r_ref > 0 else f"{r_tot} {r_noun}"
            rounds_tag = f'<span class="row-tag row-tag-rounds">{round_label}</span>'
        else:
            rounds_tag = ""

        meta_items = [f'<span class="mono">{html.escape(run["folder_id"])}</span>']
        if run.get("platform"):
            meta_items.append(f'<span>{html.escape(run["platform"])}</span>')
        meta_items.append(f'<span>{st["defects_static"]} static, {st["defects_motion"]} motion</span>')
        meta_items.append(f'<span>{st["screens_total"]} screens</span>')
        if show_ts_in_meta and timestamp_raw:
            meta_items.append(f'<span>{html.escape(timestamp_fmt)}</span>')
        meta_html = '<span class="meta-sep">&middot;</span>'.join(meta_items)

        search_blob = " ".join(
            [run["session_id"], run["folder_id"], run["app_name"], run.get("platform", ""), timestamp_raw, timestamp_fmt]
        ).lower()

        rows_html.append(
            f"""
            <a class="run-row" href="{html.escape(run['url_path'])}" data-session-id="{html.escape(run['folder_id'])}" data-search="{html.escape(search_blob)}">
              <div class="run-row-top">
                <div class="run-row-title-group">
                  <span class="status-dot {dot_cls}" aria-hidden="true"></span>
                  <span class="run-row-title">{html.escape(primary_label)}</span>
                  {latest_tag}
                  {rounds_tag}
                </div>
                <div class="run-row-right">
                  <span class="run-row-metrics">{st['paths_passed']}/{st['paths_total']} paths &middot; {st['defects_fixed']}/{st['defects_total']} fixed</span>
                  <span class="run-row-arrow" aria-hidden="true">&rarr;</span>
                </div>
              </div>
              <div class="meta-row run-row-meta">{meta_html}</div>
              <div class="progress-bar"><div class="progress-fill" style="width:{pct}%"></div></div>
            </a>
            """
        )

    rows_markup = (
        f'<div id="runs-list" class="runs-list" aria-label="Session Catalog List">\n{"".join(rows_html)}\n</div>'
        if rows_html
        else """
        <div class="empty-state">
          <div class="empty-title">No session reports yet</div>
          <p class="empty-sub">Run <code class="mono">build_report.py --session-dir ...</code> or finish an <code class="mono">/auto-refine</code> session to populate historical sessions here.</p>
        </div>
        """
    )
    search_bar_markup = (
        f"""
        <div class="filter-bar">
          <input id="run-filter" class="filter-input" type="search" placeholder="Filter by session ID, app, or platform..." autocomplete="off" />
          <span id="run-count" class="filter-count">{len(runs)} sessions</span>
        </div>
        """
        if len(runs) > 1
        else ""
    )
    latest_cta = '<a class="btn" href="/latest">Latest Session &rarr;</a>' if runs else ""

    with open(os.path.join(TEMPLATES_DIR, "hub.html"), "r", encoding="utf-8") as fh:
        tpl_html = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "hub.css"), "r", encoding="utf-8") as fh:
        tpl_css = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "hub.js"), "r", encoding="utf-8") as fh:
        tpl_js = fh.read()

    return (
        tpl_html.replace("/*__HUB_CSS__*/", tpl_css, 1)
        .replace("/*__HUB_JS__*/", tpl_js, 1)
        .replace("{{HEADING_TITLE_ESCAPED}}", html.escape(heading_title))
        .replace("{{HERO_META_HTML}}", hero_meta_html, 1)
        .replace("{{LATEST_CTA}}", latest_cta, 1)
        .replace("{{SEARCH_BAR_MARKUP}}", search_bar_markup, 1)
        .replace("{{ROWS_MARKUP}}", rows_markup, 1)
        .replace("{{RUNS_ROOT_ESCAPED}}", html.escape(os.path.abspath(runs_root)), 1)
    )


def guess_content_type(file_path: str) -> str:
    ext = os.path.splitext(file_path)[1].lower()
    if ext in EXTRA_MIME_TYPES:
        return EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(file_path)
    return guessed or "application/octet-stream"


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
    start_str, end_str = [s.strip() for s in spec.split("-", 1)]
    try:
        if start_str == "":
            suffix = int(end_str)
            return (max(0, file_size - suffix), file_size - 1) if suffix > 0 else None
        start = int(start_str)
        end = int(end_str) if end_str != "" else file_size - 1
    except ValueError:
        return None
    if start < 0 or start >= file_size or end < start:
        return None
    return (start, min(end, file_size - 1))


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: Any,
        *,
        runs_root: str,
        state_file: str,
    ) -> None:
        self.runs_root = os.path.realpath(runs_root)
        self.state_file = os.path.abspath(state_file)
        super().__init__(server_address, RequestHandlerClass)


class ReportHubHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
            self.close_connection = True

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        *,
        head_only: bool = False,
        no_store: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if no_store:
                self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
            self.close_connection = True

    def _send_json(self, status: int, payload: Any, *, head_only: bool = False) -> None:
        self._send_bytes(
            status, "application/json; charset=utf-8", json.dumps(payload, indent=2).encode("utf-8"), head_only=head_only
        )

    def _serve_file_with_ranges(self, file_path: str, *, head_only: bool = False) -> None:
        try:
            st = os.stat(file_path)
        except OSError:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
            return

        file_size = st.st_size
        content_type = guess_content_type(file_path)
        ext = os.path.splitext(file_path)[1].lower()
        etag = f'"{st.st_mtime_ns:x}-{file_size:x}"'
        last_modified = self.date_time_string(st.st_mtime)
        cache_control = "no-store" if ext in NO_STORE_EXTENSIONS else "public, max-age=60"

        range_header = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if range_header and if_range and if_range.strip() not in (etag, last_modified):
            range_header = None

        if range_header:
            parsed = parse_byte_range(range_header, file_size)
            if parsed is None:
                self._send_bytes(
                    416,
                    content_type,
                    b"",
                    head_only=True,
                    no_store=False,
                    extra_headers={
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes */{file_size}",
                        "ETag": etag,
                        "Last-Modified": last_modified,
                        "Cache-Control": cache_control,
                    },
                )
                return
            start, end = parsed
            length = (end - start) + 1
            try:
                self.send_response(206)
                self.send_header("Content-Type", content_type)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Content-Length", str(length))
                self.send_header("ETag", etag)
                self.send_header("Last-Modified", last_modified)
                self.send_header("Cache-Control", cache_control)
                self.end_headers()
                if head_only:
                    return
                with open(file_path, "rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(CHUNK_SIZE, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
                self.close_connection = True
            return

        try:
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(file_size))
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", last_modified)
            self.send_header("Cache-Control", cache_control)
            self.end_headers()
            if head_only:
                return
            with open(file_path, "rb") as fh:
                while chunk := fh.read(CHUNK_SIZE):
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
            self.close_connection = True

    def _resolve_run_asset(self, session_id: str, rel_subpath: str) -> tuple[int, str | None]:
        if "\x00" in session_id or "\x00" in rel_subpath:
            return 403, None
        if session_id in (".", "..") or not SESSION_ID_RE.match(session_id):
            return 403, None
        raw_parts = [p for p in rel_subpath.split("/") if p]
        if any(p in (".", "..") or "\\" in p for p in raw_parts):
            return 403, None

        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        candidate_report_dir = os.path.realpath(os.path.join(runs_root, session_id, "report"))
        try:
            if os.path.commonpath([runs_root, candidate_report_dir]) != runs_root:
                return 403, None
        except ValueError:
            return 403, None

        report_dir = candidate_report_dir
        if not os.path.isdir(report_dir):
            if os.path.basename(runs_root) == session_id and os.path.isdir(os.path.join(runs_root, "report")):
                report_dir = os.path.realpath(os.path.join(runs_root, "report"))
            else:
                return 404, None

        target_rel = os.path.join(*raw_parts) if raw_parts else "index.html"
        candidate = os.path.join(report_dir, target_rel)
        if os.path.isdir(candidate):
            candidate = os.path.join(candidate, "index.html")
        real_target = os.path.realpath(candidate)
        try:
            if os.path.commonpath([report_dir, real_target]) != report_dir:
                return 403, None
        except ValueError:
            return 403, None
        return (200, real_target) if os.path.isfile(real_target) else (404, None)

    def _handle_request(self, *, head_only: bool = False) -> None:
        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        raw_path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path or "/")

        if raw_path == "/favicon.ico":
            self._send_bytes(204, "text/plain", b"", head_only=True, no_store=False)
            return
        if raw_path == "/__health":
            runs = discover_runs(runs_root)
            self._send_json(
                200,
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "port": self.server.server_port,  # type: ignore[attr-defined]
                    "runs_root": runs_root,
                    "run_count": len(runs),
                },
                head_only=head_only,
            )
            return
        if raw_path in ("/api/runs", "/api/sessions"):
            runs = discover_runs(runs_root)
            self._send_json(
                200,
                {"runs_root": runs_root, "latest_session_id": runs[0]["folder_id"] if runs else None, "runs": runs, "sessions": runs},
                head_only=head_only,
            )
            return
        if raw_path in ("/", "/index.html"):
            runs = discover_runs(runs_root)
            self._send_bytes(200, "text/html; charset=utf-8", render_hub_html(runs_root, runs).encode("utf-8"), head_only=head_only)
            return
        if raw_path in ("/latest", "/latest/"):
            runs = discover_runs(runs_root)
            if not runs:
                self._send_bytes(404, "text/plain; charset=utf-8", b"No auto-refine runs found", head_only=head_only)
                return
            loc = runs[0]["url_path"]
            self._send_bytes(302, "text/plain; charset=utf-8", f"Redirecting to {loc}\n".encode("utf-8"), head_only=head_only, extra_headers={"Location": loc})
            return
        if raw_path.startswith("/runs/") or raw_path.startswith("/sessions/"):
            prefix = "/runs/" if raw_path.startswith("/runs/") else "/sessions/"
            tail = raw_path[len(prefix) :]
            if "/" not in tail:
                if not tail or tail in (".", "..") or not SESSION_ID_RE.match(tail):
                    self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden", head_only=head_only)
                    return
                loc = f"{prefix}{urllib.parse.quote(tail, safe='+-_.')}/"
                self._send_bytes(301, "text/plain; charset=utf-8", f"Moved to {loc}\n".encode("utf-8"), head_only=head_only, extra_headers={"Location": loc})
                return
            session_id, rel_subpath = tail.split("/", 1)
            status, resolved = self._resolve_run_asset(session_id, rel_subpath)
            if status != 200 or not resolved:
                self._send_bytes(status, "text/plain; charset=utf-8", b"Forbidden" if status == 403 else b"Not Found", head_only=head_only)
                return
            self._serve_file_with_ranges(resolved, head_only=head_only)
            return

        self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)

    def do_GET(self) -> None:
        self._handle_request(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_request(head_only=True)
