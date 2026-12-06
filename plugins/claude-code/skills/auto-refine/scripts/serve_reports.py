#!/usr/bin/env python3
"""Reusable per-project HTTP streaming dev server for auto-refine reports.

Features:
- Serves a Project Runs Hub at `/` listing all runs under `<runs_root>`.
- Redirects `/latest` (`302 Found`) to the newest run `/runs/<session_id>/`.
- Serves each session's offline report bundle at `/runs/<session_id>/...` with
  strict `os.path.realpath` containment checks.
- Supports HTTP Byte Range (`206 Partial Content` + `Accept-Ranges: bytes`) so
  comparison `.mp4` videos stream and scrub cleanly on desktop and mobile Safari.
- Reuses one singleton background server per `<runs_root>` across runs via
  `<runs_root>/../server.json` and `/__health` verification.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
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
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_HOST = "0.0.0.0"
PORT_RANGE_START = 41000
PORT_RANGE_SPAN = 8000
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
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9.+_-]+$")
_RUN_TOKEN_RE = re.compile(r"\b(run-[1-9][0-9]*)\b", re.IGNORECASE)


def _parse_iso_utc_safe(raw: Any) -> Optional[dt.datetime]:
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
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _infer_legacy_round_stats(
    emap: Dict[str, Any],
    state: Dict[str, Any],
    defects: List[Dict[str, Any]],
) -> Tuple[int, int]:
    """Infer `(rounds_total, rounds_refined)` when `manifest.json` lacks round counters."""
    round_order: List[str] = []
    round_runs: Dict[str, set] = {}
    round_dts: List[Tuple[str, dt.datetime]] = []
    refined_ids: set = set()

    for sr in (state.get("rounds") if isinstance(state.get("rounds"), list) else []):
        if not isinstance(sr, dict):
            continue
        rid = str(sr.get("round_id") or "").strip()
        if not rid:
            continue
        if rid not in round_order:
            round_order.append(rid)
        toks = round_runs.setdefault(rid, set())
        for raw_f in (sr.get("audited_frames") if isinstance(sr.get("audited_frames"), list) else []):
            for m in _RUN_TOKEN_RE.finditer(str(raw_f or "")):
                toks.add(m.group(1).lower())
        for m in _RUN_TOKEN_RE.finditer(str(sr.get("run_dir") or "")):
            toks.add(m.group(1).lower())
        rdt = _parse_iso_utc_safe(sr.get("recorded_at"))
        if rdt is not None:
            round_dts.append((rid, rdt))
        if isinstance(sr.get("defect_ids"), list) and len(sr["defect_ids"]) > 0:
            refined_ids.add(rid)

    for mr in (emap.get("rounds") if isinstance(emap.get("rounds"), list) else []):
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
        ev_toks: set = set()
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
    """Return the singleton state file path (`<runs_root>/../server.json`)."""
    abs_runs = os.path.abspath(runs_root)
    return os.path.abspath(os.path.join(abs_runs, "..", "server.json"))


def default_log_path(state_file: str) -> str:
    """Return the background server log file path alongside `state_file`."""
    return os.path.join(os.path.dirname(os.path.abspath(state_file)), "server.log")


def default_port_for(runs_root: str) -> int:
    """Return a deterministic port in [41000, 48999] for a project runs_root."""
    real = os.path.realpath(runs_root)
    digest = zlib.crc32(real.encode("utf-8")) & 0xFFFFFFFF
    return PORT_RANGE_START + (digest % PORT_RANGE_SPAN)


def _is_port_bindable(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _pick_free_ephemeral_port(host: str) -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()


def _read_json_safe(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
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


def _is_pid_alive(pid: Optional[int]) -> bool:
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


def _detect_lan_ips() -> List[str]:
    ips: List[str] = []
    # Primary route IP detection (does not send network traffic for UDP connect)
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
        hostname_ips = socket.gethostbyname_ex(socket.gethostname())[2]
        for ip in hostname_ips:
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass

    return ips


def detect_lan_urls(port: int, subpath: str = "/") -> List[str]:
    """Return reachable local and LAN URLs for `port` and `subpath`."""
    norm_subpath = "/" + subpath.lstrip("/") if subpath else "/"
    urls: List[str] = []
    for ip in _detect_lan_ips():
        urls.append(f"http://{ip}:{port}{norm_subpath}")
    local_url = f"http://127.0.0.1:{port}{norm_subpath}"
    if local_url not in urls:
        urls.append(local_url)
    return urls


def _build_urls(port: int, session_id: Optional[str] = None) -> Dict[str, Any]:
    lan_ips = _detect_lan_ips()
    primary_host = lan_ips[0] if lan_ips else "127.0.0.1"
    hub_path = "/"
    latest_path = "/latest"
    session_path = (
        f"/runs/{urllib.parse.quote(session_id, safe='+-_.')}/" if session_id else None
    )

    result: Dict[str, Any] = {
        "hub_url": f"http://{primary_host}:{port}{hub_path}",
        "local_hub_url": f"http://127.0.0.1:{port}{hub_path}",
        "latest_url": f"http://{primary_host}:{port}{latest_path}",
        "lan_hub_urls": detect_lan_urls(port, hub_path),
    }
    if session_path:
        result["session_url"] = f"http://{primary_host}:{port}{session_path}"
        result["local_session_url"] = f"http://127.0.0.1:{port}{session_path}"
        result["lan_session_urls"] = detect_lan_urls(port, session_path)
    return result


def discover_runs(runs_root: str) -> List[Dict[str, Any]]:
    """Discover all auto-refine runs with reports under `runs_root`, newest-first."""
    abs_runs = os.path.realpath(runs_root)
    if not os.path.isdir(abs_runs):
        return []

    discovered: List[Dict[str, Any]] = []
    entries: List[str] = []
    try:
        entries = os.listdir(abs_runs)
    except OSError:
        return []

    # Support either `<runs_root>/<session_id>/report/index.html` or `<runs_root>/report/index.html`
    candidates: List[Tuple[str, str]] = []
    direct_index = os.path.join(abs_runs, "report", "index.html")
    if os.path.isfile(direct_index):
        candidates.append((os.path.basename(abs_runs), abs_runs))

    for name in entries:
        if not name or name.startswith(".") or not SESSION_ID_RE.match(name):
            continue
        session_dir = os.path.join(abs_runs, name)
        if not os.path.isdir(session_dir):
            continue
        report_index = os.path.join(session_dir, "report", "index.html")
        if os.path.isfile(report_index):
            candidates.append((name, session_dir))

    seen_ids = set()
    for folder_id, session_dir in candidates:
        if folder_id in seen_ids:
            continue
        seen_ids.add(folder_id)

        manifest = _read_json_safe(os.path.join(session_dir, "report", "manifest.json")) or {}
        emap = _read_json_safe(os.path.join(session_dir, "exploration_map.json")) or {}
        state = _read_json_safe(os.path.join(session_dir, "state.json")) or {}
        report_index = os.path.join(session_dir, "report", "index.html")

        try:
            index_mtime = os.path.getmtime(report_index)
        except OSError:
            index_mtime = 0.0

        stats = manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {}
        session_id = str(manifest.get("session_id") or emap.get("session_id") or folder_id)
        updated_at = str(
            emap.get("updated_at")
            or manifest.get("updated_at")
            or emap.get("created_at")
            or state.get("updated_at")
            or ""
        )
        created_at = str(
            emap.get("created_at")
            or manifest.get("created_at")
            or state.get("created_at")
            or updated_at
        )

        # Fallback counters when manifest was minimal (tolerant across legacy and v1 maps)
        paths = emap.get("paths") if isinstance(emap.get("paths"), list) else []
        raw_defects = emap.get("defects")
        if isinstance(raw_defects, list):
            defects = [d for d in raw_defects if isinstance(d, dict)]
        else:
            defects = [
                d
                for p in paths
                if isinstance(p, dict)
                for d in (p.get("defects") if isinstance(p.get("defects"), list) else [])
                if isinstance(d, dict)
            ]
        raw_screens = emap.get("screens")
        screens_len = len(raw_screens) if isinstance(raw_screens, (list, dict)) else 0

        paths_total = int(stats.get("paths_total", len(paths)) or 0)
        paths_passed = int(
            stats.get(
                "paths_passed",
                sum(1 for p in paths if isinstance(p, dict) and p.get("status") == "passed"),
            )
            or 0
        )
        defects_total = int(stats.get("defects_total", len(defects)) or 0)
        defects_fixed = int(
            stats.get(
                "defects_fixed",
                sum(1 for d in defects if d.get("status") == "fixed"),
            )
            or 0
        )
        defects_static = int(
            stats.get(
                "defects_static",
                sum(1 for d in defects if (d.get("category") or "static") == "static"),
            )
            or 0
        )
        defects_motion = int(
            stats.get(
                "defects_motion",
                sum(1 for d in defects if d.get("category") == "motion"),
            )
            or 0
        )
        screens_total = int(stats.get("screens_total", screens_len) or 0)
        if "rounds_total" in stats:
            rounds_total = int(stats.get("rounds_total") or 0)
            rounds_refined = int(stats.get("rounds_refined") or 0)
        else:
            rounds_total, rounds_refined = _infer_legacy_round_stats(emap, state, defects)

        sort_timestamp = updated_at or created_at or ""
        q_folder = urllib.parse.quote(folder_id, safe="+-_.")
        discovered.append(
            {
                "folder_id": folder_id,
                "session_id": session_id,
                "app_name": str(emap.get("app_name") or state.get("app_name") or "Auto Refine"),
                "platform": str(emap.get("platform") or state.get("platform") or ""),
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
                "_sort_key": (sort_timestamp, index_mtime, folder_id),
            }
        )

    discovered.sort(key=lambda r: r["_sort_key"], reverse=True)
    for item in discovered:
        item.pop("_sort_key", None)
    return discovered


def _format_run_timestamp(iso_str: str) -> str:
    """Format an ISO-8601 timestamp into a clean human-readable label."""
    raw = str(iso_str or "").strip()
    if not raw:
        return "Unknown time"
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::\d{2})?(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", raw)
    if not m:
        return raw
    date_part, time_part, tz_part = m.group(1), m.group(2), m.group(3) or ""
    if tz_part == "Z":
        tz_label = " UTC"
    elif tz_part:
        tz_label = f" {tz_part}"
    else:
        tz_label = ""
    return f"{date_part} {time_part}{tz_label}"


def _render_hub_html(runs_root: str, runs: List[Dict[str, Any]]) -> str:
    """Render a zero-dependency Project Sessions Hub page (`RG-6`, `UX-7`)."""
    project_name = os.path.basename(os.path.dirname(os.path.abspath(runs_root)))
    if project_name in (".auto-refine", "", "/"):
        parent = os.path.basename(os.path.dirname(os.path.dirname(os.path.abspath(runs_root))))
        project_name = parent or "Auto Refine"
    elif os.path.basename(os.path.abspath(runs_root)) != "runs":
        project_name = os.path.basename(os.path.abspath(runs_root)) or project_name

    primary_app = next((r["app_name"] for r in runs if r.get("app_name")), None)
    heading_title = (
        f"{primary_app} Sessions"
        if primary_app and primary_app != "Auto Refine"
        else f"{project_name} Sessions"
    )
    latest_run = runs[0] if runs else None

    distinct_apps = {r["app_name"] for r in runs if r.get("app_name")}
    multiple_apps = len(distinct_apps) > 1
    distinct_platforms = []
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
        hero_meta_parts.append(
            f'<span class="meta-sep">&middot;</span><span>{total_rounds} {r_word}</span>'
        )
    if distinct_platforms:
        hero_meta_parts.append(
            f'<span class="meta-sep">&middot;</span><span>{html.escape(", ".join(distinct_platforms))}</span>'
        )
    hero_meta_html = "".join(hero_meta_parts)

    rows_html: List[str] = []
    for idx, run in enumerate(runs):
        st = run["stats"]
        pct = round((st["paths_passed"] / st["paths_total"]) * 100) if st["paths_total"] > 0 else 0
        is_latest = idx == 0
        all_done = (
            st["paths_total"] > 0
            and st["paths_passed"] == st["paths_total"]
            and st["defects_fixed"] == st["defects_total"]
        )
        dot_cls = "passed" if all_done else "in_progress"
        timestamp_raw = run.get("updated_at") or run.get("created_at") or ""
        timestamp_fmt = _format_run_timestamp(timestamp_raw)

        if multiple_apps:
            primary_label = run["app_name"]
            show_ts_in_meta = True
        else:
            primary_label = timestamp_fmt if timestamp_raw else run["folder_id"]
            show_ts_in_meta = False

        latest_tag = '<span class="row-tag">Latest</span>' if is_latest else ""
        r_tot = int(st.get("rounds_total") or 0)
        r_ref = int(st.get("rounds_refined") or 0)
        if r_tot > 0:
            r_noun = "round" if r_tot == 1 else "rounds"
            round_label = f"{r_tot} {r_noun} &middot; {r_ref} refined" if r_ref > 0 else f"{r_tot} {r_noun}"
            rounds_tag = f'<span class="row-tag row-tag-rounds">{round_label}</span>'
        else:
            rounds_tag = ""

        meta_items = [f'<span class="mono">{html.escape(run["folder_id"])}</span>']
        if run.get("platform"):
            meta_items.append(f'<span>{html.escape(run["platform"])}</span>')
        meta_items.append(
            f'<span>{st["defects_static"]} static, {st["defects_motion"]} motion</span>'
        )
        meta_items.append(f'<span>{st["screens_total"]} screens</span>')
        if show_ts_in_meta and timestamp_raw:
            meta_items.append(f'<span>{html.escape(timestamp_fmt)}</span>')
        meta_html = '<span class="meta-sep">&middot;</span>'.join(meta_items)

        search_blob = " ".join(
            [
                run["session_id"],
                run["folder_id"],
                run["app_name"],
                run.get("platform", ""),
                timestamp_raw,
                timestamp_fmt,
            ]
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
        """
        <div class="filter-bar">
          <input id="run-filter" class="filter-input" type="search" placeholder="Filter by session ID, app, or platform..." autocomplete="off" />
          <span id="run-count" class="filter-count">{count} sessions</span>
        </div>
        """.replace("{count}", str(len(runs)))
        if len(runs) > 1
        else ""
    )

    latest_cta = (
        '<a class="btn" href="/latest">Latest Session &rarr;</a>'
        if latest_run
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<title>{html.escape(heading_title)} &mdash; Auto Refine</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #fafaf9;
    --surface: #ffffff;
    --surface-subtle: #f2f2ef;
    --ink: #18181b;
    --ink-secondary: #52525b;
    --ink-tertiary: #71717a;
    --hairline: rgba(24, 24, 27, 0.10);
    --hairline-strong: rgba(24, 24, 27, 0.18);
    --btn-bg: linear-gradient(180deg, #ffffff 0%, #f7f7f5 100%);
    --btn-bg-hover: linear-gradient(180deg, #ffffff 0%, #f0f0ec 100%);
    --btn-shadow: 0 1px 2px rgba(24, 24, 27, 0.06), inset 0 1px 0 rgba(255, 255, 255, 0.9);
    --dot-pass: #16a34a;
    --dot-warn: #d97706;
    --dot-open: #dc2626;
  }}
  @media (prefers-color-scheme: dark) {{
    :root:not([data-theme="light"]) {{
      --bg: #0c0c0e;
      --surface: #18181b;
      --surface-subtle: #141417;
      --ink: #f4f4f5;
      --ink-secondary: #a1a1aa;
      --ink-tertiary: #71717a;
      --hairline: rgba(255, 255, 255, 0.09);
      --hairline-strong: rgba(255, 255, 255, 0.16);
      --btn-bg: linear-gradient(180deg, #222226 0%, #1a1a1e 100%);
      --btn-bg-hover: linear-gradient(180deg, #2a2a30 0%, #202025 100%);
      --btn-shadow: 0 1px 2px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.07);
      --dot-pass: #4ade80;
      --dot-warn: #fbbf24;
      --dot-open: #f87171;
    }}
  }}
  :root[data-theme="light"] {{
    color-scheme: light;
  }}
  :root[data-theme="dark"] {{
    color-scheme: dark;
    --bg: #0c0c0e;
    --surface: #18181b;
    --surface-subtle: #141417;
    --ink: #f4f4f5;
    --ink-secondary: #a1a1aa;
    --ink-tertiary: #71717a;
    --hairline: rgba(255, 255, 255, 0.09);
    --hairline-strong: rgba(255, 255, 255, 0.16);
    --btn-bg: linear-gradient(180deg, #222226 0%, #1a1a1e 100%);
    --btn-bg-hover: linear-gradient(180deg, #2a2a30 0%, #202025 100%);
    --btn-shadow: 0 1px 2px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.07);
    --dot-pass: #4ade80;
    --dot-warn: #fbbf24;
    --dot-open: #f87171;
  }}
  * {{ box-sizing: border-box; }}
  html {{
    -webkit-text-size-adjust: 100%;
  }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    font-size: 14px;
    line-height: 1.55;
    -webkit-font-smoothing: antialiased;
  }}
  .mono {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    overflow-wrap: anywhere;
    word-break: break-word;
  }}
  .micro-label {{
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.04em;
    text-transform: uppercase;
    color: var(--ink-tertiary);
    margin-bottom: 4px;
  }}
  h1 {{
    margin: 0;
    font-size: 22px;
    font-weight: 650;
    letter-spacing: -0.025em;
    line-height: 1.25;
  }}
  .page {{
    max-width: 860px;
    margin: 0 auto;
    padding: 36px 28px 72px;
  }}
  .page-header {{
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
    gap: 16px;
    flex-wrap: wrap;
    padding-bottom: 18px;
    border-bottom: 1px solid var(--hairline);
    margin-bottom: 20px;
  }}
  .header-main {{
    min-width: 0;
  }}
  .header-meta {{
    margin-top: 6px;
  }}
  .header-actions {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex: 0 0 auto;
  }}
  .btn {{
    appearance: none;
    -webkit-appearance: none;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    border: 1px solid var(--hairline-strong);
    background: var(--btn-bg);
    color: var(--ink);
    padding: 6px 12px;
    min-height: 34px;
    border-radius: 8px;
    font: inherit;
    font-size: 12.5px;
    font-weight: 500;
    text-decoration: none;
    cursor: pointer;
    touch-action: manipulation;
    box-shadow: var(--btn-shadow);
    transition: border-color 140ms ease, transform 80ms ease;
    white-space: nowrap;
  }}
  .btn:hover {{
    background: var(--btn-bg-hover);
    border-color: var(--ink-tertiary);
  }}
  .btn:active {{
    transform: translateY(0.5px);
  }}
  .icon-btn {{
    width: 34px;
    height: 34px;
    padding: 0;
    border-radius: 8px;
    flex: 0 0 auto;
  }}
  .meta-row {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 8px;
    font-size: 12.5px;
    color: var(--ink-secondary);
  }}
  .meta-sep {{
    color: var(--ink-tertiary);
  }}
  .status-dot {{
    width: 6px;
    height: 6px;
    border-radius: 999px;
    background: var(--ink-tertiary);
    flex: 0 0 auto;
  }}
  .status-dot.passed {{
    background: var(--dot-pass);
  }}
  .status-dot.in_progress {{
    background: var(--dot-warn);
  }}
  .filter-bar {{
    display: flex;
    align-items: center;
    gap: 12px;
    margin-bottom: 14px;
  }}
  .filter-input {{
    flex: 1 1 auto;
    min-width: 0;
    height: 34px;
    padding: 6px 10px;
    border: 1px solid var(--hairline-strong);
    border-radius: 7px;
    background: var(--surface);
    color: var(--ink);
    font: inherit;
    font-size: 13px;
    outline: none;
  }}
  .filter-input:focus {{
    border-color: var(--ink-tertiary);
  }}
  .filter-count {{
    font-size: 12px;
    color: var(--ink-tertiary);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }}
  .runs-list {{
    display: flex;
    flex-direction: column;
    border-top: 1px solid var(--hairline);
  }}
  .run-row {{
    display: block;
    text-decoration: none;
    color: inherit;
    padding: 15px 12px;
    border-bottom: 1px solid var(--hairline);
    border-left: 2px solid transparent;
    transition: background-color 120ms ease, border-color 120ms ease;
  }}
  .run-row:hover,
  .run-row.keyboard-selected {{
    background: rgba(128, 128, 128, 0.06);
    border-left-color: var(--ink);
    outline: none;
  }}
  .run-row-top {{
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 14px;
    flex-wrap: wrap;
  }}
  .run-row-title-group {{
    display: inline-flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
    flex-wrap: wrap;
  }}
  .run-row-title {{
    font-size: 15px;
    font-weight: 600;
    letter-spacing: -0.01em;
    color: var(--ink);
  }}
  .row-tag {{
    display: inline-flex;
    align-items: center;
    padding: 1px 6px;
    border-radius: 4px;
    border: 1px solid var(--hairline-strong);
    font-size: 10.5px;
    font-weight: 600;
    letter-spacing: 0.03em;
    text-transform: uppercase;
    color: var(--ink-secondary);
    font-variant-numeric: tabular-nums;
  }}
  .row-tag-rounds {{
    text-transform: none;
    letter-spacing: 0.01em;
    font-size: 11px;
  }}
  .run-row-right {{
    display: inline-flex;
    align-items: center;
    gap: 10px;
    margin-left: auto;
    font-size: 12.5px;
    color: var(--ink-secondary);
    font-variant-numeric: tabular-nums;
  }}
  .run-row-arrow {{
    color: var(--ink-tertiary);
    transition: transform 120ms ease, color 120ms ease;
  }}
  .run-row:hover .run-row-arrow {{
    color: var(--ink);
    transform: translateX(2px);
  }}
  .run-row-meta {{
    margin-top: 5px;
    font-size: 12px;
  }}
  .progress-bar {{
    margin-top: 10px;
    height: 2px;
    border-radius: 999px;
    background: var(--hairline);
    overflow: hidden;
  }}
  .progress-fill {{
    height: 100%;
    background: var(--dot-pass);
    border-radius: 999px;
  }}
  .empty-state {{
    border: 1px solid var(--hairline);
    border-radius: 10px;
    background: var(--surface);
    padding: 28px 20px;
    text-align: center;
  }}
  .empty-title {{
    font-size: 15px;
    font-weight: 600;
    margin-bottom: 6px;
  }}
  .empty-sub {{
    margin: 0;
    font-size: 13px;
    color: var(--ink-secondary);
  }}
  .page-footer {{
    margin-top: 28px;
    font-size: 11.5px;
    color: var(--ink-tertiary);
  }}
  .hidden {{
    display: none !important;
  }}
  @media (max-width: 640px) {{
    .page {{
      padding: 20px 16px 56px;
    }}
    .run-row {{
      padding: 14px 8px;
    }}
    .run-row-right {{
      margin-left: 14px;
    }}
    .run-row-meta > .mono {{
      flex: 1 0 100%;
    }}
    .run-row-meta > .mono + .meta-sep {{
      display: none;
    }}
  }}
</style>
</head>
<body>
  <main class="page">
    <header class="page-header">
      <div class="header-main">
        <div class="micro-label">Auto Refine &middot; Sessions</div>
        <h1>{html.escape(heading_title)}</h1>
        <div class="meta-row header-meta">{hero_meta_html}</div>
      </div>
      <div class="header-actions">
        {latest_cta}
        <button id="theme-toggle" class="btn icon-btn" type="button" aria-label="Toggle theme" title="Toggle theme"></button>
      </div>
    </header>
    {search_bar_markup}
    {rows_markup}
    <footer class="page-footer mono">{html.escape(runs_root)}</footer>
  </main>
  <script>
    (function() {{
      const root = document.documentElement;
      try {{
        const saved = localStorage.getItem('auto-refine-theme');
        if (saved === 'light' || saved === 'dark') {{
          root.setAttribute('data-theme', saved);
        }}
      }} catch (_e) {{}}
      function effectiveTheme() {{
        const attr = root.getAttribute('data-theme');
        if (attr === 'light' || attr === 'dark') return attr;
        return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
      }}
      function themeIconSvg(theme) {{
        if (theme === 'dark') {{
          return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
        }}
        return '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
      }}
      const themeBtn = document.getElementById('theme-toggle');
      function syncThemeBtn() {{
        if (themeBtn) themeBtn.innerHTML = themeIconSvg(effectiveTheme());
      }}
      syncThemeBtn();
      if (themeBtn) {{
        themeBtn.addEventListener('click', () => {{
          const next = effectiveTheme() === 'dark' ? 'light' : 'dark';
          root.setAttribute('data-theme', next);
          try {{ localStorage.setItem('auto-refine-theme', next); }} catch (_e) {{}}
          syncThemeBtn();
        }});
      }}

      const allRows = Array.from(document.querySelectorAll('.run-row'));
      let selectedIdx = -1;
      function visibleRows() {{
        return allRows.filter(r => !r.classList.contains('hidden'));
      }}
      function syncKeyboardSelection(scrollIntoView) {{
        const vis = visibleRows();
        allRows.forEach(r => r.classList.remove('keyboard-selected'));
        if (selectedIdx < 0 || vis.length === 0) return;
        if (selectedIdx >= vis.length) selectedIdx = vis.length - 1;
        const target = vis[selectedIdx];
        if (target) {{
          target.classList.add('keyboard-selected');
          if (scrollIntoView && typeof target.scrollIntoView === 'function') {{
            target.scrollIntoView({{ block: 'nearest' }});
          }}
        }}
      }}

      const filterInput = document.getElementById('run-filter');
      const countEl = document.getElementById('run-count');
      if (filterInput) {{
        filterInput.addEventListener('input', () => {{
          const q = filterInput.value.trim().toLowerCase();
          let shown = 0;
          for (const row of allRows) {{
            const hay = row.getAttribute('data-search') || '';
            const match = !q || hay.includes(q);
            row.classList.toggle('hidden', !match);
            if (match) shown += 1;
          }}
          if (countEl) countEl.textContent = shown + (shown === 1 ? ' session' : ' sessions');
          if (selectedIdx >= 0) {{
            selectedIdx = shown > 0 ? 0 : -1;
            syncKeyboardSelection(false);
          }}
        }});
      }}

      document.addEventListener('keydown', (e) => {{
        if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
        const tag = e.target && e.target.tagName;
        if (tag === 'TEXTAREA' || tag === 'SELECT') return;
        const vis = visibleRows();
        if (vis.length === 0) return;
        if (e.key === 'ArrowDown') {{
          e.preventDefault();
          selectedIdx = selectedIdx < 0 ? 0 : Math.min(vis.length - 1, selectedIdx + 1);
          syncKeyboardSelection(true);
        }} else if (e.key === 'ArrowUp') {{
          e.preventDefault();
          selectedIdx = selectedIdx <= 0 ? 0 : selectedIdx - 1;
          syncKeyboardSelection(true);
        }} else if (e.key === 'Enter' && selectedIdx >= 0 && selectedIdx < vis.length) {{
          if (e.target && e.target.classList && e.target.classList.contains('run-row')) return;
          const href = vis[selectedIdx].getAttribute('href');
          if (href) {{
            e.preventDefault();
            window.location.href = href;
          }}
        }}
      }});
    }})();
  </script>
</body>
</html>
"""


def _guess_content_type(file_path: str) -> str:
    ext = os.path.splitext(file_path)[1].lower()
    if ext in EXTRA_MIME_TYPES:
        return EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(file_path)
    return guessed or "application/octet-stream"


def _parse_byte_range(range_header: str, file_size: int) -> Optional[Tuple[int, int]]:
    """Parse a single HTTP Range header (`bytes=start-end`). Returns None if invalid."""
    if not range_header:
        return None
    header = range_header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_str, end_str = spec.split("-", 1)
    start_str = start_str.strip()
    end_str = end_str.strip()
    if file_size <= 0:
        return None
    try:
        if start_str == "":
            # Suffix byte range: bytes=-N
            suffix = int(end_str)
            if suffix <= 0:
                return None
            start = max(0, file_size - suffix)
            end = file_size - 1
            return (start, end)
        start = int(start_str)
        end = int(end_str) if end_str != "" else file_size - 1
    except ValueError:
        return None
    if start < 0 or start >= file_size or end < start:
        return None
    end = min(end, file_size - 1)
    return (start, end)


class ReusableThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: Tuple[str, int],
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
        extra_headers: Optional[Dict[str, str]] = None,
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
        body = json.dumps(payload, indent=2).encode("utf-8")
        self._send_bytes(
            status,
            "application/json; charset=utf-8",
            body,
            head_only=head_only,
            no_store=True,
        )

    def _serve_file_with_ranges(self, file_path: str, *, head_only: bool = False) -> None:
        try:
            st = os.stat(file_path)
        except OSError:
            self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)
            return

        file_size = st.st_size
        content_type = _guess_content_type(file_path)
        ext = os.path.splitext(file_path)[1].lower()
        no_store = ext in NO_STORE_EXTENSIONS
        etag = f'"{st.st_mtime_ns:x}-{file_size:x}"'
        last_modified = self.date_time_string(st.st_mtime)
        cache_control = "no-store" if no_store else "public, max-age=60"

        range_header = self.headers.get("Range")
        if_range = self.headers.get("If-Range")
        if range_header and if_range:
            if_range_val = if_range.strip()
            if if_range_val != etag and if_range_val != last_modified:
                range_header = None

        if range_header:
            parsed = _parse_byte_range(range_header, file_size)
            if parsed is None:
                try:
                    self.send_response(416)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("ETag", etag)
                    self.send_header("Last-Modified", last_modified)
                    self.send_header("Cache-Control", cache_control)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
                    self.close_connection = True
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
                while True:
                    chunk = fh.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
            self.close_connection = True

    def _resolve_run_asset(self, session_id: str, rel_subpath: str) -> Tuple[int, Optional[str]]:
        if "\x00" in session_id or "\x00" in rel_subpath:
            return 403, None
        if session_id in (".", "..") or not SESSION_ID_RE.match(session_id):
            return 403, None

        # Reject parent traversal segments in URL path upfront (before filesystem probes)
        raw_parts = [p for p in rel_subpath.split("/") if p]
        if any(p in (".", "..") or "\\" in p for p in raw_parts):
            return 403, None

        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        candidate_report_dir = os.path.realpath(os.path.join(runs_root, session_id, "report"))
        try:
            root_common = os.path.commonpath([runs_root, candidate_report_dir])
        except ValueError:
            return 403, None
        if root_common != runs_root:
            return 403, None

        report_dir = candidate_report_dir
        if not os.path.isdir(report_dir):
            # Fallback if runs_root itself is a single session directory matching session_id
            if os.path.basename(runs_root) == session_id and os.path.isdir(
                os.path.join(runs_root, "report")
            ):
                report_dir = os.path.realpath(os.path.join(runs_root, "report"))
            else:
                return 404, None

        target_rel = os.path.join(*raw_parts) if raw_parts else "index.html"
        candidate = os.path.join(report_dir, target_rel)
        if os.path.isdir(candidate):
            candidate = os.path.join(candidate, "index.html")
        real_target = os.path.realpath(candidate)

        try:
            common = os.path.commonpath([report_dir, real_target])
        except ValueError:
            return 403, None
        if common != report_dir:
            return 403, None
        if not os.path.isfile(real_target):
            return 404, None
        return 200, real_target

    def _handle_request(self, *, head_only: bool = False) -> None:
        runs_root = self.server.runs_root  # type: ignore[attr-defined]
        parsed = urllib.parse.urlsplit(self.path)
        raw_path = urllib.parse.unquote(parsed.path or "/")

        if raw_path == "/favicon.ico":
            try:
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, socket.timeout, OSError):
                self.close_connection = True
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
                {
                    "runs_root": runs_root,
                    "latest_session_id": runs[0]["folder_id"] if runs else None,
                    "runs": runs,
                    "sessions": runs,
                },
                head_only=head_only,
            )
            return

        if raw_path in ("/", "/index.html"):
            runs = discover_runs(runs_root)
            html_bytes = _render_hub_html(runs_root, runs).encode("utf-8")
            self._send_bytes(
                200,
                "text/html; charset=utf-8",
                html_bytes,
                head_only=head_only,
                no_store=True,
            )
            return

        if raw_path in ("/latest", "/latest/"):
            runs = discover_runs(runs_root)
            if not runs:
                self._send_bytes(
                    404,
                    "text/plain; charset=utf-8",
                    b"No auto-refine runs found",
                    head_only=head_only,
                )
                return
            location = runs[0]["url_path"]
            self._send_bytes(
                302,
                "text/plain; charset=utf-8",
                f"Redirecting to {location}\n".encode("utf-8"),
                head_only=head_only,
                no_store=True,
                extra_headers={"Location": location},
            )
            return

        if raw_path.startswith("/runs/") or raw_path.startswith("/sessions/"):
            prefix = "/runs/" if raw_path.startswith("/runs/") else "/sessions/"
            tail = raw_path[len(prefix) :]
            if "/" not in tail:
                if not tail or tail in (".", "..") or not SESSION_ID_RE.match(tail):
                    self._send_bytes(403, "text/plain; charset=utf-8", b"Forbidden", head_only=head_only)
                    return
                location = f"{prefix}{urllib.parse.quote(tail, safe='+-_.')}/"
                self._send_bytes(
                    301,
                    "text/plain; charset=utf-8",
                    f"Moved to {location}\n".encode("utf-8"),
                    head_only=head_only,
                    no_store=True,
                    extra_headers={"Location": location},
                )
                return

            session_id, rel_subpath = tail.split("/", 1)
            status, resolved = self._resolve_run_asset(session_id, rel_subpath)
            if status != 200 or not resolved:
                msg = b"Forbidden" if status == 403 else b"Not Found"
                self._send_bytes(status, "text/plain; charset=utf-8", msg, head_only=head_only)
                return
            self._serve_file_with_ranges(resolved, head_only=head_only)
            return

        self._send_bytes(404, "text/plain; charset=utf-8", b"Not Found", head_only=head_only)

    def do_GET(self) -> None:
        self._handle_request(head_only=False)

    def do_HEAD(self) -> None:
        self._handle_request(head_only=True)


def _probe_health(host: str, port: int, runs_root: str, timeout: float = 0.6) -> Optional[Dict[str, Any]]:
    url = f"http://{host}:{port}/__health"
    req = urllib.request.Request(url, method="GET")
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
    port: Optional[int] = None,
    state_file: Optional[str] = None,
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

    state_payload = {
        "pid": os.getpid(),
        "host": host,
        "port": bound_port,
        "runs_root": abs_runs,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _atomic_write_json(abs_state, state_payload)

    stop_requested = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        httpd._BaseServer__shutdown_request = True  # type: ignore[attr-defined]

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        httpd.server_close()
        existing = _read_json_safe(abs_state)
        if existing and existing.get("pid") == os.getpid():
            try:
                os.unlink(abs_state)
            except OSError:
                pass
    return 0 if stop_requested else 0


def ensure_server(
    runs_root: str,
    *,
    host: str = DEFAULT_HOST,
    port: Optional[int] = None,
    state_file: Optional[str] = None,
    session_id: Optional[str] = None,
    wait_timeout: float = 5.0,
) -> Dict[str, Any]:
    """Ensure a single background streaming server is running for `runs_root`."""
    abs_runs = os.path.realpath(runs_root)
    os.makedirs(abs_runs, exist_ok=True)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))

    existing = _read_json_safe(abs_state)
    if existing:
        old_pid = existing.get("pid")
        old_port = existing.get("port")
        old_root = existing.get("runs_root")
        port_matches = port is None or port == old_port
        if (
            isinstance(old_pid, int)
            and isinstance(old_port, int)
            and _is_pid_alive(old_pid)
            and os.path.realpath(str(old_root or "")) == abs_runs
            and port_matches
        ):
            health = _probe_health("127.0.0.1", old_port, abs_runs)
            if health is not None:
                urls = _build_urls(old_port, session_id=session_id)
                return {
                    "running": True,
                    "reused": True,
                    "pid": old_pid,
                    "port": old_port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "run_count": health.get("run_count", 0),
                    **urls,
                }

    # Check deterministic port (or requested port) even if state file was missing
    probe_port = port if port is not None else default_port_for(abs_runs)
    health = _probe_health("127.0.0.1", probe_port, abs_runs)
    if health is not None and isinstance(health.get("pid"), int):
        adopted_state = {
            "pid": int(health["pid"]),
            "host": host,
            "port": probe_port,
            "runs_root": abs_runs,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        _atomic_write_json(abs_state, adopted_state)
        urls = _build_urls(probe_port, session_id=session_id)
        return {
            "running": True,
            "reused": True,
            "pid": int(health["pid"]),
            "port": probe_port,
            "runs_root": abs_runs,
            "state_file": abs_state,
            "run_count": health.get("run_count", 0),
            **urls,
        }

    # Pick concrete free port if deterministic port is busy with another service
    chosen_port = probe_port
    if port is None and not _is_port_bindable(host, chosen_port):
        chosen_port = _pick_free_ephemeral_port(host)

    # Clear stale state file before spawning so polling detects the new child's write
    if existing:
        try:
            os.unlink(abs_state)
        except OSError:
            pass

    log_path = default_log_path(abs_state)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    log_fh = open(log_path, "ab")
    try:
        cmd = [
            sys.executable,
            "-B",
            os.path.abspath(__file__),
            "serve",
            "--runs-root",
            abs_runs,
            "--host",
            host,
            "--port",
            str(chosen_port),
            "--state-file",
            abs_state,
        ]
        proc = subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            close_fds=True,
        )
    finally:
        log_fh.close()

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        cur_state = _read_json_safe(abs_state)
        live_port = int(cur_state["port"]) if cur_state and isinstance(cur_state.get("port"), int) else chosen_port
        if live_port > 0:
            health = _probe_health("127.0.0.1", live_port, abs_runs, timeout=0.35)
            if health is not None:
                urls = _build_urls(live_port, session_id=session_id)
                return {
                    "running": True,
                    "reused": False,
                    "pid": int(health.get("pid") or proc.pid),
                    "port": live_port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "log_file": log_path,
                    "run_count": health.get("run_count", 0),
                    **urls,
                }
        time.sleep(0.05)

    raise RuntimeError(
        f"Failed to start serve_reports.py on {host}:{chosen_port} within {wait_timeout}s; check {log_path}"
    )


def server_status(
    runs_root: str,
    *,
    state_file: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Return status metadata for the per-project server."""
    abs_runs = os.path.realpath(runs_root)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    state = _read_json_safe(abs_state)
    if state and isinstance(state.get("pid"), int) and isinstance(state.get("port"), int):
        pid = int(state["pid"])
        port = int(state["port"])
        if _is_pid_alive(pid):
            health = _probe_health("127.0.0.1", port, abs_runs)
            if health is not None:
                urls = _build_urls(port, session_id=session_id)
                return {
                    "running": True,
                    "pid": pid,
                    "port": port,
                    "runs_root": abs_runs,
                    "state_file": abs_state,
                    "run_count": health.get("run_count", 0),
                    **urls,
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
    state_file: Optional[str] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Stop the per-project server recorded in `state_file`."""
    abs_runs = os.path.realpath(runs_root)
    abs_state = os.path.abspath(state_file or default_state_path(abs_runs))
    state = _read_json_safe(abs_state)
    if not state or not isinstance(state.get("pid"), int):
        return {"stopped": False, "reason": "not_running", "state_file": abs_state}

    pid = int(state["pid"])
    if not _is_pid_alive(pid):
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
    while time.monotonic() < deadline:
        if not _is_pid_alive(pid):
            break
        time.sleep(0.05)

    if _is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    try:
        os.unlink(abs_state)
    except OSError:
        pass
    return {"stopped": True, "pid": pid, "state_file": abs_state}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Auto-refine per-project streaming report server")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("ensure", "serve", "status", "stop"):
        p = sub.add_parser(name)
        p.add_argument("--runs-root", required=True, help="Directory containing <session_id>/report/ bundles")
        p.add_argument("--state-file", default=None, help="Override path to server.json")
        if name in ("ensure", "serve"):
            p.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 0.0.0.0)")
            p.add_argument("--port", type=int, default=None, help="Bind port (default: deterministic per project)")
        if name in ("ensure", "status"):
            p.add_argument("--session", default=None, help="Highlight direct URL for this session ID")
        if name in ("ensure", "status", "stop"):
            p.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "serve":
        return run_server(
            args.runs_root,
            host=args.host,
            port=args.port,
            state_file=args.state_file,
        )

    if args.command == "ensure":
        info = ensure_server(
            args.runs_root,
            host=args.host,
            port=args.port,
            state_file=args.state_file,
            session_id=args.session,
        )
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            verb = "Reused" if info.get("reused") else "Started"
            print(f"{verb} auto-refine report server (pid={info['pid']}, port={info['port']})")
            if info.get("session_url"):
                print(f"Latest Session: {info['session_url']}")
            print(f"Runs Hub:       {info['hub_url']}")
            print(f"Latest Redirect:{info['latest_url']}")
        return 0

    if args.command == "status":
        info = server_status(args.runs_root, state_file=args.state_file, session_id=args.session)
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            if info["running"]:
                print(f"Running (pid={info['pid']}, port={info['port']}, runs={info['run_count']})")
                print(f"Runs Hub: {info['hub_url']}")
            else:
                print(f"Stopped (runs={info['run_count']})")
        return 0

    if args.command == "stop":
        info = stop_server(args.runs_root, state_file=args.state_file)
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            print("Stopped" if info.get("stopped") else f"Not stopped ({info.get('reason')})")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
