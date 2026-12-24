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
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from typing import Any

# --- report/hub_discovery.py ---

DEFAULT_HOST = "0.0.0.0"
PORT_RANGE_START = 41000
PORT_RANGE_SPAN = 8000
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9.+_-]+$")
_RUN_TOKEN_RE = re.compile(r"\b(run-[1-9][0-9]*)\b", re.IGNORECASE)


def _parse_iso_utc_safe(raw: Any) -> dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(dt.timezone.utc)


def _infer_legacy_round_stats(
    emap: dict[str, Any],
    state: dict[str, Any],
    defects: list[dict[str, Any]],
) -> tuple[int, int]:
    round_order: list[str] = []
    round_runs: dict[str, set[str]] = {}
    round_dts: list[tuple[str, dt.datetime]] = []
    refined_ids: set[str] = set()

    for sr in state.get("rounds") if isinstance(state.get("rounds"), list) else []:
        if not isinstance(sr, dict):
            continue
        rid = str(sr.get("round_id") or "").strip()
        if not rid:
            continue
        if rid not in round_order:
            round_order.append(rid)
        toks = round_runs.setdefault(rid, set())
        for raw_f in sr.get("audited_frames") if isinstance(sr.get("audited_frames"), list) else []:
            for m in _RUN_TOKEN_RE.finditer(str(raw_f or "")):
                toks.add(m.group(1).lower())
        for m in _RUN_TOKEN_RE.finditer(str(sr.get("run_dir") or "")):
            toks.add(m.group(1).lower())
        rdt = _parse_iso_utc_safe(sr.get("recorded_at"))
        if rdt is not None:
            round_dts.append((rid, rdt))
        if isinstance(sr.get("defect_ids"), list) and len(sr["defect_ids"]) > 0:
            refined_ids.add(rid)

    for mr in emap.get("rounds") if isinstance(emap.get("rounds"), list) else []:
        if not isinstance(mr, dict):
            continue
        rid = str(mr.get("round_id") or "").strip()
        if not rid:
            continue
        if rid not in round_order:
            round_order.append(rid)
        toks = round_runs.setdefault(rid, set())
        for m in _RUN_TOKEN_RE.finditer(str(mr.get("run_dir") or "")):
            toks.add(m.group(1).lower())
        rdt = _parse_iso_utc_safe(mr.get("recorded_at"))
        if rdt is not None and not any(x == rid for x, _ in round_dts):
            round_dts.append((rid, rdt))
        if isinstance(mr.get("defect_ids"), list) and len(mr["defect_ids"]) > 0:
            refined_ids.add(rid)

    round_dts.sort(key=lambda item: item[1])
    unmatched_defects = 0
    for d in defects:
        drid = str(d.get("round_id") or "").strip()
        if drid:
            if drid not in round_order:
                round_order.append(drid)
            refined_ids.add(drid)
            continue
        ev_toks: set[str] = set()
        for side_key in ("after", "before"):
            side = d.get(side_key) if isinstance(d.get(side_key), dict) else {}
            for field in ("frame", "video", "run_dir"):
                for m in _RUN_TOKEN_RE.finditer(str(side.get(field) or "")):
                    ev_toks.add(m.group(1).lower())
        matched_rid = next((rid for rid in round_order if ev_toks.intersection(round_runs.get(rid, set()))), None)
        if not matched_rid and round_dts:
            ddt = _parse_iso_utc_safe(d.get("updated_at") or d.get("created_at"))
            if ddt is not None:
                tol = dt.timedelta(seconds=15)
                matched_rid = next((rid for rid, rdt in round_dts if ddt <= rdt + tol), round_dts[-1][0])
        if matched_rid:
            refined_ids.add(matched_rid)
        else:
            unmatched_defects += 1

    rounds_total = len(round_order)
    if rounds_total == 0:
        return (0, 0)
    rounds_refined = len(refined_ids)
    if rounds_refined == 0 and unmatched_defects > 0:
        rounds_refined = min(rounds_total, unmatched_defects)
    return (rounds_total, min(rounds_total, rounds_refined))


def default_state_path(runs_root: str) -> str:
    return os.path.abspath(os.path.join(os.path.abspath(runs_root), "..", "server.json"))


def default_log_path(state_file: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(state_file)), "server.log")


def default_port_for(runs_root: str) -> int:
    real = os.path.realpath(runs_root)
    digest = zlib.crc32(real.encode("utf-8")) & 0xFFFFFFFF
    return PORT_RANGE_START + (digest % PORT_RANGE_SPAN)


def is_port_bindable(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def pick_free_ephemeral_port(host: str) -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def read_json_safe(path: str) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".server-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def is_pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def detect_lan_ips() -> list[str]:
    ips: list[str] = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127.") and ip not in ips:
            ips.append(ip)
    except OSError:
        pass
    finally:
        sock.close()

    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def detect_lan_urls(port: int, subpath: str = "/") -> list[str]:
    norm_subpath = "/" + subpath.lstrip("/") if subpath else "/"
    urls = [f"http://{ip}:{port}{norm_subpath}" for ip in detect_lan_ips()]
    local_url = f"http://127.0.0.1:{port}{norm_subpath}"
    if local_url not in urls:
        urls.append(local_url)
    return urls


def build_urls(port: int, session_id: str | None = None) -> dict[str, Any]:
    lan_ips = detect_lan_ips()
    primary_host = lan_ips[0] if lan_ips else "127.0.0.1"
    session_path = f"/runs/{urllib.parse.quote(session_id, safe='+-_.')}/" if session_id else None
    result: dict[str, Any] = {
        "hub_url": f"http://{primary_host}:{port}/",
        "local_hub_url": f"http://127.0.0.1:{port}/",
        "latest_url": f"http://{primary_host}:{port}/latest",
        "lan_hub_urls": detect_lan_urls(port, "/"),
    }
    if session_path:
        result["session_url"] = f"http://{primary_host}:{port}{session_path}"
        result["local_session_url"] = f"http://127.0.0.1:{port}{session_path}"
        result["lan_session_urls"] = detect_lan_urls(port, session_path)
    return result


def discover_runs(runs_root: str) -> list[dict[str, Any]]:
    """Discover all auto-refine runs with reports under `runs_root`, newest-first."""
    abs_runs = os.path.realpath(runs_root)
    if not os.path.isdir(abs_runs):
        return []
    try:
        entries = os.listdir(abs_runs)
    except OSError:
        return []

    candidates: list[tuple[str, str]] = []
    if os.path.isfile(os.path.join(abs_runs, "report", "index.html")):
        candidates.append((os.path.basename(abs_runs), abs_runs))
    for name in entries:
        if name and not name.startswith(".") and SESSION_ID_RE.match(name):
            session_dir = os.path.join(abs_runs, name)
            if os.path.isdir(session_dir) and os.path.isfile(os.path.join(session_dir, "report", "index.html")):
                candidates.append((name, session_dir))

    discovered: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for folder_id, session_dir in candidates:
        if folder_id in seen_ids:
            continue
        seen_ids.add(folder_id)

        manifest = read_json_safe(os.path.join(session_dir, "report", "manifest.json")) or {}
        emap = read_json_safe(os.path.join(session_dir, "exploration_map.json")) or {}
        brief = read_json_safe(os.path.join(session_dir, "brief.json")) or {}
        defects_doc = read_json_safe(os.path.join(session_dir, "defects.json")) or {}
        state = read_json_safe(os.path.join(session_dir, "state.json")) or {}
        report_index = os.path.join(session_dir, "report", "index.html")
        try:
            index_mtime = os.path.getmtime(report_index)
        except OSError:
            index_mtime = 0.0

        stats = manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {}
        session_id = str(manifest.get("session_id") or folder_id)
        updated_at = str(
            emap.get("updated_at") or manifest.get("updated_at") or emap.get("created_at") or state.get("updated_at") or ""
        )
        created_at = str(emap.get("created_at") or manifest.get("created_at") or state.get("created_at") or updated_at)

        edges = [e for e in (emap.get("edges") or []) if isinstance(e, dict)]
        defects = [d for d in (defects_doc.get("defects") or []) if isinstance(d, dict)]
        nodes = [n for n in (emap.get("nodes") or []) if isinstance(n, dict) and n.get("kind") == "state"]
        screens_len = len({str(n.get("screen") or "") for n in nodes if n.get("screen")})

        paths_total = int(stats.get("paths_total", len(edges)) or 0)
        paths_passed = int(
            stats.get("paths_passed", sum(1 for e in edges if e.get("status") == "passed")) or 0
        )
        defects_total = int(stats.get("defects_total", len(defects)) or 0)
        defects_fixed = int(stats.get("defects_fixed", sum(1 for d in defects if d.get("status") == "fixed")) or 0)
        defects_static = int(
            stats.get("defects_static", sum(1 for d in defects if (d.get("category") or "static") == "static")) or 0
        )
        defects_motion = int(stats.get("defects_motion", sum(1 for d in defects if d.get("category") == "motion")) or 0)
        screens_total = int(stats.get("screens_total", screens_len) or 0)
        if "rounds_total" in stats:
            rounds_total = int(stats.get("rounds_total") or 0)
            rounds_refined = int(stats.get("rounds_refined") or 0)
        else:
            rounds_total, rounds_refined = _infer_legacy_round_stats(emap, state, defects)

        dest = brief.get("destination") if isinstance(brief.get("destination"), dict) else {}
        q_folder = urllib.parse.quote(folder_id, safe="+-_.")
        discovered.append(
            {
                "folder_id": folder_id,
                "session_id": session_id,
                "app_name": str(dest.get("name") or dest.get("target") or state.get("app_name") or "Auto Refine"),
                "platform": str(dest.get("platform") or state.get("platform") or ""),
                "created_at": created_at,
                "updated_at": updated_at,
                "url_path": f"/runs/{q_folder}/",
                "session_url_path": f"/sessions/{q_folder}/",
                "stats": {
                    "screens_total": screens_total,
                    "paths_total": paths_total,
                    "paths_passed": paths_passed,
                    "defects_total": defects_total,
                    "defects_fixed": defects_fixed,
                    "defects_static": defects_static,
                    "defects_motion": defects_motion,
                    "rounds_total": rounds_total,
                    "rounds_refined": rounds_refined,
                    "packaged_media_files": int(stats.get("packaged_media_files", 0) or 0),
                },
                "_sort_key": (updated_at or created_at or "", index_mtime, folder_id),
            }
        )

    discovered.sort(key=lambda r: r["_sort_key"], reverse=True)
    for item in discovered:
        item.pop("_sort_key", None)
    return discovered


def format_run_timestamp(iso_str: str) -> str:
    raw = str(iso_str or "").strip()
    if not raw:
        return "Unknown time"
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2})?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", raw)
    if not m:
        return raw
    date_part, time_part, tz_part = m.group(1), m.group(2), m.group(3) or ""
    tz_label = " UTC" if tz_part == "Z" else (f" {tz_part}" if tz_part else "")
    return f"{date_part} {time_part}{tz_label}"


# --- report/hub_handler.py ---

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


# --- report/hub_daemon.py ---

def _resolve_serve_cli() -> str:
    cli = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "serve_reports.py"))
    return cli if os.path.isfile(cli) else os.path.abspath(__file__)


def probe_health(host: str, port: int, runs_root: str, timeout: float = 0.6) -> dict[str, Any] | None:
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


def run_server(
    runs_root: str,
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    state_file: str | None = None,
) -> int:
    """Run the foreground HTTP server until SIGINT/SIGTERM."""
    abs_runs = os.path.realpath(runs_root)
    os.makedirs(abs_runs, exist_ok=True)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    chosen_port = port if port is not None else default_port_for(abs_runs)

    httpd = ReusableThreadingHTTPServer(
        (host, chosen_port),
        ReportHubHandler,
        runs_root=abs_runs,
        state_file=abs_state,
    )
    bound_port = int(httpd.server_port)

    atomic_write_json(
        abs_state,
        {
            "pid": os.getpid(),
            "host": host,
            "port": bound_port,
            "runs_root": abs_runs,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )

    def _on_signal(_signum: int, _frame: Any) -> None:
        httpd._BaseServer__shutdown_request = True  # type: ignore[attr-defined]

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        httpd.server_close()
        existing = read_json_safe(abs_state)
        if existing and existing.get("pid") == os.getpid():
            try:
                os.unlink(abs_state)
            except OSError:
                pass
    return 0


def ensure_server(
    runs_root: str,
    *,
    host: str = DEFAULT_HOST,
    port: int | None = None,
    state_file: str | None = None,
    session_id: str | None = None,
    wait_timeout: float = 5.0,
) -> dict[str, Any]:
    """Ensure a single background streaming server is running for `runs_root`."""
    abs_runs = os.path.realpath(runs_root)
    os.makedirs(abs_runs, exist_ok=True)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))

    existing = read_json_safe(abs_state)
    if existing:
        old_pid = existing.get("pid")
        old_port = existing.get("port")
        old_root = existing.get("runs_root")
        if (
            isinstance(old_pid, int)
            and isinstance(old_port, int)
            and is_pid_alive(old_pid)
            and os.path.realpath(str(old_root or "")) == abs_runs
            and (port is None or port == old_port)
        ):
            health = probe_health("127.0.0.1", old_port, abs_runs)
            if health is not None:
                return {
                    "running": True,
                    "reused": True,
                    "pid": old_pid,
                    "port": old_port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "run_count": health.get("run_count", 0),
                    **build_urls(old_port, session_id=session_id),
                }

    probe_port = port if port is not None else default_port_for(abs_runs)
    health = probe_health("127.0.0.1", probe_port, abs_runs)
    if health is not None and isinstance(health.get("pid"), int):
        atomic_write_json(
            abs_state,
            {
                "pid": int(health["pid"]),
                "host": host,
                "port": probe_port,
                "runs_root": abs_runs,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        return {
            "running": True,
            "reused": True,
            "pid": int(health["pid"]),
            "port": probe_port,
            "runs_root": abs_runs,
            "state_file": abs_state,
            "run_count": health.get("run_count", 0),
            **build_urls(probe_port, session_id=session_id),
        }

    chosen_port = probe_port
    if port is None and not is_port_bindable(host, chosen_port):
        chosen_port = pick_free_ephemeral_port(host)

    if existing:
        try:
            os.unlink(abs_state)
        except OSError:
            pass

    log_path = default_log_path(abs_state)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "ab") as log_fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                _resolve_serve_cli(),
                "serve",
                "--runs-root",
                abs_runs,
                "--host",
                host,
                "--port",
                str(chosen_port),
                "--state-file",
                abs_state,
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            close_fds=True,
        )

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        cur_state = read_json_safe(abs_state)
        live_port = int(cur_state["port"]) if cur_state and isinstance(cur_state.get("port"), int) else chosen_port
        if live_port > 0:
            health = probe_health("127.0.0.1", live_port, abs_runs, timeout=0.35)
            if health is not None:
                return {
                    "running": True,
                    "reused": False,
                    "pid": int(health.get("pid") or proc.pid),
                    "port": live_port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "log_file": log_path,
                    "run_count": health.get("run_count", 0),
                    **build_urls(live_port, session_id=session_id),
                }
        time.sleep(0.05)

    raise RuntimeError(
        f"Failed to start serve_reports.py on {host}:{chosen_port} within {wait_timeout}s; check {log_path}"
    )


def server_status(
    runs_root: str,
    *,
    state_file: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Return status metadata for the per-project server."""
    abs_runs = os.path.realpath(runs_root)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    state = read_json_safe(abs_state)
    if state and isinstance(state.get("pid"), int) and isinstance(state.get("port"), int):
        pid, port = int(state["pid"]), int(state["port"])
        if is_pid_alive(pid):
            health = probe_health("127.0.0.1", port, abs_runs)
            if health is not None:
                return {
                    "running": True,
                    "pid": pid,
                    "port": port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "run_count": health.get("run_count", 0),
                    **build_urls(port, session_id=session_id),
                }

    return {
        "running": False,
        "pid": None,
        "port": None,
        "runs_root": abs_runs,
        "state_file": abs_state,
        "run_count": len(discover_runs(abs_runs)),
    }


def stop_server(
    runs_root: str,
    *,
    state_file: str | None = None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Stop the per-project server recorded in `state_file`."""
    abs_runs = os.path.realpath(runs_root)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    state = read_json_safe(abs_state)
    if not state or not isinstance(state.get("pid"), int):
        return {"stopped": False, "reason": "not_running", "state_file": abs_state}

    pid = int(state["pid"])
    if not is_pid_alive(pid):
        try:
            os.unlink(abs_state)
        except OSError:
            pass
        return {"stopped": False, "reason": "stale_state_removed", "pid": pid, "state_file": abs_state}

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and is_pid_alive(pid):
        time.sleep(0.05)

    if is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    try:
        os.unlink(abs_state)
    except OSError:
        pass
    return {"stopped": True, "pid": pid, "state_file": abs_state}
