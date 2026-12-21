"""Session report discovery, port allocation, LAN URL resolution, and server state helpers."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import socket
import tempfile
from typing import Any
import urllib.parse
import zlib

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
        state = read_json_safe(os.path.join(session_dir, "state.json")) or {}
        report_index = os.path.join(session_dir, "report", "index.html")
        try:
            index_mtime = os.path.getmtime(report_index)
        except OSError:
            index_mtime = 0.0

        stats = manifest.get("stats") if isinstance(manifest.get("stats"), dict) else {}
        session_id = str(manifest.get("session_id") or emap.get("session_id") or folder_id)
        updated_at = str(
            emap.get("updated_at") or manifest.get("updated_at") or emap.get("created_at") or state.get("updated_at") or ""
        )
        created_at = str(emap.get("created_at") or manifest.get("created_at") or state.get("created_at") or updated_at)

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
            stats.get("paths_passed", sum(1 for p in paths if isinstance(p, dict) and p.get("status") == "passed")) or 0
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
