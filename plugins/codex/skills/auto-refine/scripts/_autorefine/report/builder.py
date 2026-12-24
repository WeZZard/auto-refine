"""Offline Before/After comparison report builder, v2 projection, graph layout, and media packaging (Layer 4)."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import suppress
from typing import Any

from _autorefine.capture.probe import resolve_simulator_display_profile
from _autorefine.common import is_real_image_file, load_json, probe_image_dimensions, save_json, utc_now_iso
from _autorefine.ledger import load_defects, normalize_annotations, summarize_behaviors
from _autorefine.map import ENTRY_NODE_ID, extract_capture_settled_frame, load_map, validate_map
from _autorefine.session import evaluate_session_completion, resolve_baseline_path, write_session_manifest

TEMPLATES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "templates"))
_RUN_TOKEN_RE = re.compile(r"(?:^|[/\\])(run-[1-9][0-9]*)(?:$|[/\\])", re.IGNORECASE)
_RUN_INLINE_RE = re.compile(r"\b(run-[1-9][0-9]*)\b", re.IGNORECASE)
_INTERNAL_SOURCE_RE = re.compile(r"\bsource[\s_-]*(?:artifact|entry)\b|^source$", re.IGNORECASE)
_INTERNAL_DEST_RE = re.compile(r"\bdestination[\s_-]*(?:app|project)\b|^destination$", re.IGNORECASE)
_ROUND_STATUS_MAP = {"pass": "passed", "passed": "passed", "fail": "failed", "failed": "failed", "in_progress": "in_progress", "deferred": "deferred"}

KNOWN_DISPLAY_SPECS: dict[tuple[int, int], tuple[str, float, float, str]] = {
    (1320, 2868): ("iPhone Pro Max", 460.0, 3.0, "phone"), (1290, 2796): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1284, 2778): ("iPhone Plus / Pro Max", 458.0, 3.0, "phone"), (1260, 2736): ("iPhone Air", 460.0, 3.0, "phone"),
    (1206, 2622): ("iPhone Pro", 460.0, 3.0, "phone"), (1179, 2556): ("iPhone", 460.0, 3.0, "phone"),
    (1170, 2532): ("iPhone", 460.0, 3.0, "phone"), (1080, 2340): ("iPhone mini", 476.0, 3.0, "phone"),
    (1242, 2688): ("iPhone Max", 458.0, 3.0, "phone"), (1125, 2436): ("iPhone X / XS", 458.0, 3.0, "phone"),
    (828, 1792): ("iPhone 11 / XR", 326.0, 2.0, "phone"), (750, 1334): ("iPhone SE", 326.0, 2.0, "phone"),
    (2064, 2752): ("iPad Pro 13-inch", 264.0, 2.0, "tablet"), (2048, 2732): ("iPad Pro 12.9-inch", 264.0, 2.0, "tablet"),
    (1668, 2420): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"), (1668, 2388): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1640, 2360): ("iPad Air", 264.0, 2.0, "tablet"), (1620, 2160): ("iPad", 264.0, 2.0, "tablet"),
    (1488, 2266): ("iPad mini", 326.0, 2.0, "tablet"),
}


def _read_template(name: str) -> str:
    with open(os.path.join(TEMPLATES_DIR, name), "r", encoding="utf-8") as fh:
        return fh.read()


def _load_json_safe(path: str) -> dict[str, Any]:
    try:
        return load_json(path) if os.path.isfile(path) else {}
    except (OSError, ValueError):
        return {}


def _load_optional_json(path: str) -> dict[str, Any]:
    """Read a JSON object when `path` exists; return `{}` only when `path` is absent."""
    return load_json(path) if os.path.isfile(path) else {}


def _rel_path(path: str | None, out_dir: str) -> str | None:
    return os.path.relpath(path, out_dir).replace(os.sep, "/") if path else None


def _parse_iso_utc(raw: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not isinstance(raw, str) or not (s := raw.strip()):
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


def _extract_run_tokens(*values: Any) -> list[str]:
    """Extract ordered normalized `run-<N>` tokens from frame/video/run_dir strings."""
    found: list[str] = []
    for raw in values:
        if raw and (text := str(raw).strip()):
            for regex in (_RUN_TOKEN_RE, _RUN_INLINE_RE):
                for match in regex.finditer(text):
                    if (tok := match.group(1).lower()) not in found:
                        found.append(tok)
    return found


def _resolve_media_path(raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
    if not raw_path or not (cand := str(raw_path).strip()):
        return None
    if os.path.isabs(cand):
        return cand if os.path.isfile(cand) else None
    for base in (session_dir, repo_root, os.getcwd()):
        if os.path.isfile(joined := os.path.abspath(os.path.join(base, cand))):
            return joined
    return None


def _atomic_copy_file(src_path: str, dst_path: str) -> None:
    """Copy `src_path` to a fresh sibling temp file and atomically replace `dst_path`."""
    dst_abs = os.path.abspath(dst_path)
    dst_dir = os.path.dirname(dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dst_dir, prefix=f".{os.path.basename(dst_abs)}.", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(src_path, tmp_path)
        os.replace(tmp_path, dst_abs)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


def _copy_image_asset(src_path: str | None, dst_dir: str, stem: str, *, require_real: bool = False) -> str | None:
    if not src_path or not os.path.isfile(src_path) or (require_real and not is_real_image_file(src_path)):
        return None
    ext = os.path.splitext(src_path)[1].lower()
    dst_path = os.path.join(dst_dir, f"{stem}{ext if ext in ('.png', '.jpg', '.jpeg', '.webp', '.gif') else '.png'}")
    if os.path.abspath(src_path) != os.path.abspath(dst_path):
        _atomic_copy_file(src_path, dst_path)
    return dst_path


def infer_display_profile_from_dimensions(width_px: int, height_px: int, platform: str = "") -> dict[str, Any]:
    """Infer physical screen size and PPI from pixel dimensions and platform."""
    w, h = max(1, int(width_px)), max(1, int(height_px))
    short_px, long_px = (w, h) if w <= h else (h, w)
    plat_lower = str(platform or "").strip().lower()

    if (short_px, long_px) in KNOWN_DISPLAY_SPECS:
        name, ppi, scale, form_factor = KNOWN_DISPLAY_SPECS[(short_px, long_px)]
        source = "pixel_table"
    elif "ios" in plat_lower or "ipados" in plat_lower:
        aspect = long_px / float(max(1, short_px))
        if short_px >= 1400 or aspect < 1.6:
            name, ppi, scale, form_factor = ("iPad", 264.0, 2.0, "tablet")
        elif short_px < 500:
            name, ppi, scale, form_factor = ("iPhone Compact", 163.0, 1.0, "phone")
        else:
            name, ppi, scale, form_factor = ("iPhone", 460.0, 3.0, "phone")
        source = "platform_heuristic"
    else:
        name, ppi, scale, form_factor = ("macOS Display", 220.0, 2.0, "desktop") if max(w, h) >= 1600 else ("Desktop Window", 110.0, 1.0, "desktop")
        source = "platform_heuristic"

    return {
        "device_name": name, "width_px": w, "height_px": h, "scale": scale, "ppi": ppi,
        "physical_width_mm": round((w / ppi) * 25.4, 2), "physical_height_mm": round((h / ppi) * 25.4, 2),
        "form_factor": form_factor, "source": source,
    }


def resolve_session_display_profile(session_dir: str, raw_map: dict[str, Any], packaged_paths: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve physical device display metadata from recordings or captured frame sizes."""
    run_dirs: list[str] = [
        rd for p in raw_map.get("paths", [])
        for rd in (
            *[(p.get(k) or {}).get("run_dir") for k in ("baseline", "final")],
            *[(d.get(k) or {}).get("run_dir") for d in p.get("defects", []) for k in ("before", "after")],
        ) if rd
    ]
    if os.path.isdir(session_dir):
        run_dirs.extend(os.path.join(session_dir, e) for e in sorted(os.listdir(session_dir)) if e.startswith("run-"))

    seen_metas: set[str] = set()
    candidate_metas: list[str] = []
    for rd in run_dirs:
        cases_dir = os.path.join(rd if os.path.isabs(rd) else os.path.abspath(os.path.join(session_dir, rd)), "cases")
        if os.path.isdir(cases_dir):
            for entry in sorted(os.listdir(cases_dir)):
                if os.path.isfile(mpath := os.path.join(cases_dir, entry, "recording_meta.json")) and mpath not in seen_metas:
                    seen_metas.add(mpath)
                    candidate_metas.append(mpath)

    fallback_udid: str | None = None
    for mpath in candidate_metas:
        meta = _load_json_safe(mpath)
        disp = meta.get("device_display")
        if isinstance(disp, dict) and disp.get("physical_width_mm") and disp.get("physical_height_mm"):
            return disp
        if not fallback_udid and isinstance(meta.get("udid"), str) and meta["udid"].strip():
            fallback_udid = meta["udid"].strip()

    if fallback_udid:
        with suppress(Exception):
            if (resolved := resolve_simulator_display_profile(fallback_udid)) is not None:
                return resolved

    for p in packaged_paths:
        for snap in [p.get(k) for k in ("final", "baseline")] + [d.get(k) for d in p.get("defects", []) for k in ("after", "before")]:
            if isinstance(snap, dict) and isinstance(dim := (snap.get("frame_size") or snap.get("video_size")), list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                return infer_display_profile_from_dimensions(dim[0], dim[1], str(raw_map.get("platform") or ""))
    return None


def _capture_to_snapshot(capture: Any) -> dict[str, Any] | None:
    if isinstance(capture, str) and capture.strip():
        return {"overview_frame": capture.strip(), "video": None, "note": "", "case_id": "", "run_dir": ""}
    if isinstance(capture, dict):
        frame, video = extract_capture_settled_frame(capture), str(capture.get("video") or "").strip() or None
        if frame or video:
            return {"overview_frame": frame, "video": video, "note": str(capture.get("note") or ""), "case_id": str(capture.get("case_id") or ""), "run_dir": str(capture.get("run_dir") or "")}
    return None


def _normalize_defect_for_report(defect: dict[str, Any], primary_screen: str) -> dict[str, Any]:
    before_obj, after_obj = dict(defect.get("before") or {}), dict(defect.get("after") or {})
    merged_anns = [
        ann for raw_anns, side in ((defect.get("annotations"), "both"), (before_obj.get("annotations"), "before"), (after_obj.get("annotations"), "after"))
        if isinstance(raw_anns, list) for ann in normalize_annotations(raw_anns, default_side=side)
    ]
    out: dict[str, Any] = {
        "defect_id": str(defect.get("defect_id") or ""), "title": str(defect.get("title") or defect.get("defect_id") or ""),
        "category": str(defect.get("category") or "static"), "severity": str(defect.get("severity") or "medium"),
        "status": str(defect.get("status") or "open"), "scene_screen": primary_screen, "step_index": 1,
        "node_ids": list(defect.get("node_ids") or []), "edge_ids": list(defect.get("edge_ids") or []),
        "behavior_ids": list(defect.get("behavior_ids") or []), "before": before_obj, "after": after_obj,
        "annotations": merged_anns, "what_changed": list(defect.get("what_changed") or []),
        "fix_summary": str(defect.get("fix_summary") or ""), "changed_files": list(defect.get("changed_files") or []),
        "round_id": defect.get("round_id"), "wave": defect.get("wave"),
    }
    if defect.get("source_frame"):
        out["source_reference"] = {"frame": str(defect["source_frame"]), "note": str(defect.get("source_note") or "")}
    return out


def _edge_display_title(edge: dict[str, Any], to_screen: str) -> str:
    if edge.get("action"):
        return str(edge["action"])
    kind = str(edge.get("kind") or "ui_action")
    if kind == "launch":
        return f"Launch {to_screen.replace('_', ' ').title()}"
    if kind == "environment_change":
        delta = edge.get("delta") if isinstance(edge.get("delta"), dict) else {}
        summary = ", ".join(f"{k}={v}" for k, v in sorted(delta.items()))
        return f"Environment: {summary}" if summary else f"Environment change on {to_screen}"
    return f"Dataset: {edge.get('dataset_id') or to_screen}" if kind == "dataset_change" else str(edge.get("id") or to_screen)


def project_v2_session_for_report(session_dir: str, raw_map: dict[str, Any]) -> dict[str, Any]:
    """Project `exploration_map.json` v2 + `defects.json` + `brief.json` into screen-collapsed report inputs."""
    session_abs = os.path.abspath(session_dir)
    brief, state = _load_optional_json(os.path.join(session_abs, "brief.json")), _load_optional_json(os.path.join(session_abs, "state.json"))
    defects_path = os.path.join(session_abs, "defects.json")
    defects = load_defects(defects_path) if os.path.isfile(defects_path) else []

    dest = brief.get("destination") or {}
    nodes_by_id: dict[str, dict[str, Any]] = {}
    screens_by_id: dict[str, dict[str, Any]] = {
        ENTRY_NODE_ID: {"screen_id": ENTRY_NODE_ID, "title": "Entry", "description": "Permanent virtual launch entry point.", "accessibility_summary": "", "sample_frame": None}
    }
    for node in raw_map.get("nodes") or []:
        if isinstance(node, dict) and node.get("id"):
            nid = str(node["id"])
            nodes_by_id[nid] = node
            if nid != ENTRY_NODE_ID:
                screen = str(node.get("screen") or nid)
                screens_by_id.setdefault(screen, {"screen_id": screen, "title": str(node.get("title") or screen.replace("_", " ").replace("-", " ").title()), "description": "", "accessibility_summary": "", "sample_frame": None})

    edges = [e for e in (raw_map.get("edges") or []) if isinstance(e, dict) and e.get("id")]
    edge_by_id = {str(e["id"]): e for e in edges}
    incoming_edge_by_node: dict[str, str] = {}
    for e in edges:
        if to_nid := str(e.get("to") or ""):
            incoming_edge_by_node.setdefault(to_nid, str(e["id"]))

    defects_by_edge: dict[str, list[dict[str, Any]]] = {}
    fallback_eid = str(edges[0]["id"]) if edges else ""
    for d in defects:
        d_edges = [str(eid) for eid in (d.get("edge_ids") or []) if str(eid) in edge_by_id]
        d_nodes = [str(nid) for nid in (d.get("node_ids") or []) if str(nid) in nodes_by_id]
        target_eid = d_edges[0] if d_edges else next((incoming_edge_by_node[n] for n in d_nodes if n in incoming_edge_by_node), fallback_eid)
        screen_nid = d_nodes[0] if d_nodes else (str(edge_by_id[target_eid].get("to") or "") if target_eid in edge_by_id else "")
        primary_screen = str((nodes_by_id.get(screen_nid) or {}).get("screen") or "")
        if target_eid:
            defects_by_edge.setdefault(target_eid, []).append(_normalize_defect_for_report(d, primary_screen))

    def _screen_of(nid: str) -> str:
        return ENTRY_NODE_ID if nid == ENTRY_NODE_ID else str((nodes_by_id.get(nid) or {}).get("screen") or nid)

    projected_paths: list[dict[str, Any]] = []
    for edge in edges:
        eid = str(edge["id"])
        from_screen, to_screen = _screen_of(str(edge.get("from") or ENTRY_NODE_ID)), _screen_of(str(edge.get("to") or ENTRY_NODE_ID))
        to_node = nodes_by_id.get(str(edge.get("to") or ENTRY_NODE_ID)) or {}
        title = _edge_display_title(edge, to_screen)
        conditions = dict(to_node.get("environment") or {})
        if to_node.get("dataset_id"):
            conditions["dataset_id"] = to_node["dataset_id"]
        surface = edge.get("surface") if isinstance(edge.get("surface"), dict) else {}
        projected_paths.append({
            "path_id": eid, "title": title, "priority": "P0" if edge.get("kind") == "launch" else "P1",
            "status": str(edge.get("status") or "pending"), "entry_screen": from_screen, "focus_screen": to_screen,
            "direct_entry": False, "discovery_source": str(surface.get("kind") or edge.get("kind") or "accessibility"),
            "conditions": conditions, "tags": [str(edge.get("kind") or "ui_action")],
            "steps": [{"step_index": 1, "from_screen": from_screen, "to_screen": to_screen, "action": title, "accessibility_target": str(surface.get("target") or ""), "expected_outcome": ""}],
            "baseline": _capture_to_snapshot(edge.get("initial_capture")),
            "final": _capture_to_snapshot(edge.get("final_capture")),
            "source_reference": _capture_to_snapshot(edge.get("source_capture")),
            "defects": defects_by_edge.get(eid, []),
        })

    return {
        "session_id": os.path.basename(session_abs),
        "app_name": str(dest.get("name") or dest.get("target") or state.get("app_name") or "Application"),
        "platform": str(dest.get("platform") or state.get("platform") or ""),
        "root_screen": ENTRY_NODE_ID,
        "discovery_sources": ["accessibility_tree", "responder_chain", "environment"],
        "screens": list(screens_by_id.values()),
        "paths": projected_paths,
        "rounds": list(state.get("rounds") or []),
    }


def _make_round_entry(
    rid: str, r_idx: int, label: str, *, wave: int | None = None, commit: str = "", status: str = "passed",
    duration_sec: float | None = None, recorded_at: str = "", notes: str = "", path_ids: list[str] | None = None,
    primary_path_id: str = "", defect_keys: list[str] | None = None, defects_fixed: int = 0, run_dirs: list[str] | None = None,
) -> dict[str, Any]:
    d_keys = list(defect_keys or [])
    return {
        "round_id": rid, "round_index": r_idx, "label": label, "wave": wave, "commit": commit, "status": status,
        "duration_sec": duration_sec, "recorded_at": recorded_at, "notes": notes, "path_ids": list(path_ids or []),
        "primary_path_id": primary_path_id, "defect_ids": [k.split("::", 1)[1] for k in d_keys if "::" in k],
        "defect_keys": d_keys, "defects_total": len(d_keys), "defects_fixed": defects_fixed,
        "refined": len(d_keys) > 0, "run_dirs": list(run_dirs or []),
    }


def _merge_round_record(rec: dict[str, Any], src: dict[str, Any], known_pids: set[str], *, from_map: bool) -> None:
    if from_map and isinstance(src.get("round_index"), int) and src["round_index"] > 0:
        rec["round_index"] = src["round_index"]
    if isinstance(src.get("wave"), int) and src["wave"] > 0:
        rec["wave"] = src["wave"]
    if not from_map or src.get("status"):
        rec["status"] = _ROUND_STATUS_MAP.get(str(src.get("status") or "").strip().lower(), "passed")
    dur = src.get("duration_sec") if from_map else (src.get("total_duration_sec") if src.get("total_duration_sec") is not None else src.get("duration_sec"))
    if dur is not None and (not from_map or rec["duration_sec"] is None):
        with suppress(TypeError, ValueError):
            rec["duration_sec"] = round(float(dur), 2)
    for field in ("recorded_at", "notes"):
        if src.get(field) and (not from_map or not rec[field]):
            rec[field] = str(src[field]).strip()
    for cp in (str(x or "").strip() for x in ([src.get("path_id"), *(src.get("path_ids") or [])] if from_map else [src.get("path_id")])):
        if cp and cp in known_pids and cp not in rec["path_ids"]:
            rec["path_ids"].append(cp)
    for did in (str(x or "").strip() for x in (src.get("defect_ids") or [])):
        if did and did not in rec["defect_ids"]:
            rec["defect_ids"].append(did)
    tok_inputs = (src.get("run_dir"),) if from_map else (*(src.get("audited_frames") or []), src.get("run_dir"))
    for tok in _extract_run_tokens(*tok_inputs):
        if tok not in rec["run_tokens"]:
            rec["run_tokens"].append(tok)


def reconstruct_session_rounds(session_dir: str, raw_map: dict[str, Any], packaged_paths: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    """Reconstruct per-round isolated metadata across `state.json` and `exploration_map.json`."""
    state_data = _load_optional_json(os.path.join(session_dir, "state.json"))
    wave_commits: dict[int, str] = {}
    round_to_wave: dict[str, int] = {}
    for w_entry in state_data.get("waves") or []:
        if isinstance(w_entry, dict) and isinstance(w_num := w_entry.get("wave"), int) and w_num > 0:
            wave_commits[w_num] = str(w_entry.get("commit") or "").strip()
            for rid in w_entry.get("rounds") or []:
                if r_clean := str(rid or "").strip():
                    round_to_wave.setdefault(r_clean, w_num)

    known_pids = {p["path_id"] for p in packaged_paths}
    round_map: dict[str, dict[str, Any]] = {}

    def _ensure(rid: str) -> dict[str, Any]:
        return round_map.setdefault(rid, {
            "round_id": rid, "round_index": None, "wave": round_to_wave.get(rid), "status": "passed",
            "duration_sec": None, "recorded_at": "", "notes": "", "path_ids": [], "defect_ids": [], "run_tokens": [],
        })

    for source, from_map in ((state_data.get("rounds"), False), (raw_map.get("rounds"), True)):
        for entry in source or []:
            if isinstance(entry, dict) and (rid := str(entry.get("round_id") or "").strip()):
                _merge_round_record(_ensure(rid), entry, known_pids, from_map=from_map)

    raw_paths = raw_map.get("paths") or []
    for rp in raw_paths:
        if not isinstance(rp, dict):
            continue
        rpid = str(rp.get("path_id") or "").strip()
        for snap_key in ("baseline", "final"):
            if isinstance(snap := rp.get(snap_key), dict) and (rid := str(snap.get("round_id") or "").strip()):
                if rpid in known_pids and rpid not in (rec := _ensure(rid))["path_ids"]:
                    rec["path_ids"].append(rpid)
        for rd in rp.get("defects") or []:
            if isinstance(rd, dict) and (rid := str(rd.get("round_id") or "").strip()):
                rec = _ensure(rid)
                if isinstance(rd.get("wave"), int) and rd["wave"] > 0 and not rec["wave"]:
                    rec["wave"] = rd["wave"]
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)

    raw_path_by_id = {str(rp.get("path_id") or ""): rp for rp in raw_paths if isinstance(rp, dict) and rp.get("path_id")}
    pkg_path_by_id = {p["path_id"]: p for p in packaged_paths}

    if not round_map:
        distinct_runs = sorted({
            int(m.group(1)) for rp in raw_paths if isinstance(rp, dict) for rd in (rp.get("defects") or []) if isinstance(rd, dict)
            for toks in [_extract_run_tokens(*((rd.get(sk) or {}).get(f) for sk in ("after", "before") if isinstance(rd.get(sk), dict) for f in ("frame", "video", "run_dir")))]
            if toks and (m := re.match(r"^run-([1-9][0-9]*)$", toks[0]))
        })
        if len(distinct_runs) >= 2:
            for idx, rnum in enumerate(distinct_runs, start=1):
                rec = _ensure(f"round_{idx:02d}")
                rec["round_index"] = idx
                rec["run_tokens"].append(f"run-{rnum}")
        else:
            out_rounds: list[dict[str, Any]] = []
            for idx, pkg_p in enumerate(packaged_paths, start=1):
                rid, label = f"round_{idx:02d}", f"Round {idx}"
                d_keys: list[str] = []
                fixed_cnt = 0
                for pkg_d in pkg_p.get("defects") or []:
                    pkg_d.update(round_id=rid, round_index=idx, round_label=label)
                    d_keys.append(f"{pkg_p['path_id']}::{pkg_d['defect_id']}")
                    fixed_cnt += int(pkg_d.get("status") == "fixed")
                st = pkg_p.get("status") if pkg_p.get("status") in ("passed", "in_progress", "deferred") else "passed"
                out_rounds.append(_make_round_entry(rid, idx, label, status=st, path_ids=[pkg_p["path_id"]], primary_path_id=pkg_p["path_id"], defect_keys=d_keys, defects_fixed=fixed_cnt))
            return (out_rounds, len(out_rounds) > 1)

    round_list = list(round_map.values())
    for pos, rec in enumerate(round_list, start=1):
        if not rec["round_index"]:
            rec["round_index"] = int(m_num.group(1)) if (m_num := re.search(r"0*([1-9][0-9]*)$", rec["round_id"])) else pos
        rec["_recorded_dt"], rec["defect_keys"] = _parse_iso_utc(rec.get("recorded_at")), []

    dated_rounds = sorted([r for r in round_list if r["_recorded_dt"] is not None], key=lambda r: r["_recorded_dt"])
    for pkg_p in packaged_paths:
        pid = pkg_p["path_id"]
        raw_defects = {str(rd.get("defect_id") or ""): rd for rd in ((raw_path_by_id.get(pid) or {}).get("defects") or []) if isinstance(rd, dict) and rd.get("defect_id")}
        for pkg_d in pkg_p.get("defects") or []:
            did, rd = pkg_d["defect_id"], raw_defects.get(pkg_d["defect_id"]) or {}
            erid = str(rd.get("round_id") or pkg_d.get("round_id") or "").strip()
            chosen = (
                round_map.get(erid)
                or next((c for c in round_list if did in c["defect_ids"] and (not c["path_ids"] or pid in c["path_ids"])), None)
                or next((c for c in round_list if did in c["defect_ids"]), None)
            )
            if chosen is None:
                for sk in ("after", "before"):
                    sobj = rd.get(sk) or {}
                    if (tok_set := set(_extract_run_tokens(sobj.get("frame"), sobj.get("video"), sobj.get("run_dir")))) and (matches := [c for c in round_list if tok_set & set(c["run_tokens"])]):
                        chosen = next((c for c in matches if pid in c["path_ids"]), matches[0])
                        break
            if chosen is None and dated_rounds and (d_dt := _parse_iso_utc(rd.get("updated_at") or rd.get("created_at"))) is not None:
                chosen = next((c for c in dated_rounds if d_dt <= c["_recorded_dt"] + dt.timedelta(seconds=15)), dated_rounds[-1])
            if chosen is None:
                chosen = next((c for c in round_list if pid in c["path_ids"]), round_list[-1] if round_list else None)
            if chosen is not None:
                if (d_key := f"{pid}::{did}") not in chosen["defect_keys"]:
                    chosen["defect_keys"].append(d_key)
                if pid not in chosen["path_ids"]:
                    chosen["path_ids"].append(pid)
                pkg_d["round_id"] = chosen["round_id"]

    for idx, rec in enumerate(round_list):
        if not rec["path_ids"] and (r_toks := set(rec["run_tokens"])):
            rec["path_ids"].extend(
                pid for pid, rp in raw_path_by_id.items()
                if pid not in rec["path_ids"] and r_toks & set(_extract_run_tokens(*((rp.get(sk) or {}).get(f) for sk in ("baseline", "final") for f in ("run_dir", "overview_frame"))))
            )
        if not rec["path_ids"] and rec["notes"]:
            notes_low = rec["notes"].lower()
            rec["path_ids"].extend(p["path_id"] for p in packaged_paths if p["path_id"].lower() in notes_low and p["path_id"] not in rec["path_ids"])
        if not rec["path_ids"] and rec["_recorded_dt"] is not None:
            prev_dt, upper_dt = (round_list[idx - 1]["_recorded_dt"] if idx > 0 else None), rec["_recorded_dt"] + dt.timedelta(seconds=15)
            for pid, rp in raw_path_by_id.items():
                if pid not in rec["path_ids"] and any((sdt := _parse_iso_utc((rp.get(sk) or {}).get("recorded_at"))) is not None and sdt <= upper_dt and (prev_dt is None or sdt > prev_dt) for sk in ("baseline", "final")):
                    rec["path_ids"].append(pid)
        if not rec["path_ids"] and len(packaged_paths) == 1:
            rec["path_ids"].append(packaged_paths[0]["path_id"])

    defect_lookup = {f"{p['path_id']}::{d['defect_id']}": d for p in packaged_paths for d in (p.get("defects") or [])}
    used_indices: set[int] = set()
    packaged_rounds: list[dict[str, Any]] = []
    for seq_num, rec in enumerate(round_list, start=1):
        r_idx = seq_num if (cand_idx := int(rec["round_index"] or seq_num)) in used_indices else cand_idx
        used_indices.add(r_idx)
        label, w_num = f"Round {r_idx}", rec["wave"] if isinstance(rec.get("wave"), int) else None
        fixed_cnt = 0
        for d_key in rec["defect_keys"]:
            if (d_obj := defect_lookup.get(d_key)) is not None:
                d_obj.update(round_id=rec["round_id"], round_index=r_idx, round_label=label)
                if w_num is not None and d_obj.get("wave") is None:
                    d_obj["wave"] = w_num
                fixed_cnt += int(d_obj.get("status") == "fixed")
        primary_pid = rec["path_ids"][0] if rec["path_ids"] else (packaged_paths[0]["path_id"] if packaged_paths else "")
        packaged_rounds.append(_make_round_entry(
            rec["round_id"], r_idx, label, wave=w_num, commit=wave_commits.get(w_num, "") if w_num is not None else "",
            status=rec["status"], duration_sec=rec["duration_sec"], recorded_at=rec["recorded_at"], notes=rec["notes"],
            path_ids=rec["path_ids"], primary_path_id=primary_pid if primary_pid in pkg_path_by_id else "",
            defect_keys=rec["defect_keys"], defects_fixed=fixed_cnt, run_dirs=rec["run_tokens"],
        ))
    return (packaged_rounds, True)


def sanitize_display_label(raw: Any, fallback: str) -> str:
    """Strip raw internal source/destination schema identifiers from user-facing labels."""
    text = str(raw or "").strip()
    if text.lower().startswith("your "):
        text = text[5:].strip()
    text = re.sub(r"\s+", " ", _INTERNAL_DEST_RE.sub("App", _INTERNAL_SOURCE_RE.sub("Prototype", text))).strip()
    return (text[0].upper() + text[1:]) if text else fallback


def escape_markdown_cell(raw: Any) -> str:
    """Escape pipes and collapse newlines so multi-line text stays on a single Markdown table row."""
    s = str(raw if raw is not None else "").replace("\r\n", "\n").replace("\r", "\n")
    return "<br>".join(part.strip() for part in s.split("\n")).replace("|", "\\|")


def _load_baseline_divergences(session_dir: str, brief: dict[str, Any] | None, repo_root: str) -> list[dict[str, Any]]:
    candidates: list[str] = []
    if ref := str(_load_optional_json(os.path.join(session_dir, "manifest.json")).get("baseline_ref") or "").strip():
        candidates.append(ref if os.path.isabs(ref) else os.path.join(repo_root, ref))
    if isinstance(brief, dict):
        dest = brief.get("destination") or {}
        proj, tgt, plat = str(dest.get("project_path") or ""), str(dest.get("target") or dest.get("name") or ""), str(dest.get("platform") or "")
        if proj and tgt and plat:
            candidates.append(resolve_baseline_path(proj, tgt, plat))
    for cand in candidates:
        if os.path.isfile(cand):
            return [d for d in (load_json(cand).get("divergences") or []) if isinstance(d, dict)]
    return []


def package_source_context(
    *, session_dir: str, raw_map: dict[str, Any], packaged_paths: list[dict[str, Any]],
    repo_root: str, out_dir: str, include_raw_instructions: bool = False,
) -> dict[str, Any] | None:
    """Package source reference frames, observed behaviors, and committed baseline divergences."""
    brief_path, behaviors_path = os.path.join(session_dir, "brief.json"), os.path.join(session_dir, "behaviors.json")
    brief = load_json(brief_path) if os.path.isfile(brief_path) else None
    beh_summary = summarize_behaviors(behaviors_path)
    beh_items = list(_load_optional_json(behaviors_path).get("behaviors") or [])
    divergences = _load_baseline_divergences(session_dir, brief, repo_root)

    raw_paths_by_id = {str(p.get("path_id")): p for p in (raw_map.get("paths") or []) if isinstance(p, dict) and p.get("path_id")}
    any_source_media = False

    def _attach(target: dict[str, Any], snap: Any, key: str, dst_dir: str) -> None:
        nonlocal any_source_media
        if isinstance(snap, dict) and snap.get(key):
            src_abs = _resolve_media_path(str(snap[key]), session_dir, repo_root)
            if rel := _rel_path(_copy_image_asset(src_abs, dst_dir, "source_reference", require_real=True), out_dir):
                target["source_reference"] = {"frame_rel": rel, "note": str(snap.get("note") or "")}
                any_source_media = True

    for pkg_p in packaged_paths:
        pid = pkg_p["path_id"]
        raw_p = raw_paths_by_id.get(pid) or {}
        _attach(pkg_p, raw_p.get("source_reference"), "overview_frame", os.path.join(out_dir, "media", pid))
        raw_defs = {str(d.get("defect_id")): d for d in (raw_p.get("defects") or []) if isinstance(d, dict) and d.get("defect_id")}
        for pkg_d in pkg_p.get("defects") or []:
            _attach(pkg_d, (raw_defs.get(pkg_d["defect_id"]) or {}).get("source_reference"), "frame", os.path.join(out_dir, "media", pid, pkg_d["defect_id"]))

    source, destination = (brief or {}).get("source") or {}, (brief or {}).get("destination") or {}
    if not (bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype") or bool(beh_summary and beh_summary.get("total", 0) > 0) or divergences or any_source_media):
        return None

    source_label = sanitize_display_label("Prototype" if source.get("kind") == "prototype" else "Source Product", "Prototype")
    app_label = sanitize_display_label(destination.get("name") or destination.get("target") or raw_map.get("app_name") or "App", "App")
    if isinstance(beh_summary, dict):
        beh_summary = {**beh_summary, "source_label": source_label, "app_label": app_label}

    raw_instructions = [str(i.get("quote")) for i in ((brief or {}).get("instructions") or []) if isinstance(i, dict) and str(i.get("quote") or "").strip()]
    publish_quotes = bool(include_raw_instructions or (brief or {}).get("publish_raw_instructions"))
    guidelines = [{k: str(g.get(k) or "") for k in ("title", "url", "platform", "version", "retrieved_at")} for g in ((brief or {}).get("guidelines") or []) if isinstance(g, dict)]
    return {
        "source_label": source_label, "app_label": app_label, "source_sha256": source.get("sha256"),
        "instruction_count": len(raw_instructions), "instructions": raw_instructions if publish_quotes else [],
        "guidelines": guidelines, "completion_status": str(evaluate_session_completion(session_dir).get("completion_status") or "in_progress"),
        "behavior_summary": beh_summary, "behaviors": beh_items, "divergences": divergences,
    }


def render_markdown_sections(model: dict[str, Any]) -> str:
    """Render Markdown summary blocks for source alignment, behaviors, and back-port items."""
    if not isinstance(ctx := model.get("source_context"), dict):
        return ""
    src_lbl, app_lbl = sanitize_display_label(ctx.get("source_label"), "Prototype"), sanitize_display_label(ctx.get("app_label"), "App")
    badge = {"complete": "COMPLETE", "in_progress": "IN PROGRESS"}.get(str(ctx.get("completion_status") or "incomplete"), "INCOMPLETE")
    lines = ["", f"## {src_lbl} Alignment & Observed Behaviors", "", f"- **Session Completion Status:** `{badge}`"]
    if ctx.get("source_sha256"):
        lines.append(f"- **Locked {src_lbl} SHA-256:** `{ctx['source_sha256'][:16]}…`")
    if isinstance(beh_sum := ctx.get("behavior_summary"), dict) and beh_sum.get("total", 0) > 0:
        lines.append(f"- **Observed Behaviors Implemented:** {beh_sum['implemented_count']} / {beh_sum['total']} ({beh_sum['remaining_count']} remaining)")
        if (ja := beh_sum.get("judge_agreement") or {}).get("agreement_rate") is not None:
            lines.append(f"- **Two-Judge Agreement:** {round(float(ja['agreement_rate']) * 100.0, 1)}% ({ja['initial_agreements']}/{ja['judged_with_two_judges']})")
    if ctx.get("instructions"):
        lines.extend(["- **Instructions (verbatim):**", *(f'  - "{q}"' for q in ctx["instructions"])])
    elif ctx.get("instruction_count"):
        lines.append(f"- **Recorded User Instructions:** {ctx['instruction_count']} entry(s) stored in `brief.json` (omitted from network report by default)")

    if behaviors := ctx.get("behaviors") or []:
        lines.extend(["", f"| Behavior | Given / When | Observed in {escape_markdown_cell(src_lbl)} | Observed in {escape_markdown_cell(app_lbl)} | Status |", "| --- | --- | --- | --- | --- |"])
        for b in behaviors:
            if isinstance(b, dict):
                app_obs = ((b.get("app_observation") or {}).get("then_app")) or "—"
                gw = f"Given {b.get('given', '')} When {b.get('when', '')}"
                t_cell = f"{escape_markdown_cell(b.get('title', b.get('behavior_id')))} (`{escape_markdown_cell(b.get('behavior_id'))}`)"
                lines.append(f"| {t_cell} | {escape_markdown_cell(gw)} | {escape_markdown_cell(b.get('then_source', ''))} | {escape_markdown_cell(app_obs)} | `{escape_markdown_cell(b.get('status', 'pending'))}` |")

    if divs := ctx.get("divergences") or []:
        lines.extend(["", f"### App-Only Fixes & {src_lbl} Back-Port List", ""])
        for d in divs:
            ep = f" (`{d['edge_id']}`)" if d.get("edge_id") else ""
            lines.append(f"- **`{d.get('divergence_id')}`**{ep}: {d.get('summary')} — **Back-port:** {d.get('backport_suggestion')}")
    lines.append("")
    return "\n".join(lines)


def render_defect_three_way_table(defect: dict[str, Any], source_label: str) -> list[str] | None:
    """Return 3-column Markdown table lines when a defect includes a source reference frame."""
    if not isinstance(src_ref := defect.get("source_reference"), dict) or not src_ref.get("frame_rel"):
        return None
    clean_lbl = escape_markdown_cell(sanitize_display_label(source_label, "Prototype"))
    b_cell = f"![App Before]({defect['before']['frame_rel']})" if defect["before"]["frame_rel"] else "_No frame_"
    a_cell = f"![App After]({defect['after']['frame_rel']})" if defect["after"]["frame_rel"] else "_No frame_"
    return ["", f"| {clean_lbl} | App Before | App After |", "| --- | --- | --- |", f"| ![{clean_lbl}]({src_ref['frame_rel']}) | {b_cell} | {a_cell} |"]


def inject_source_html(html_text: str, model: dict[str, Any]) -> str:
    """Inject static `source_alignment.{css,js}` + sanitized `source_context` JSON when present."""
    if not isinstance(ctx := model.get("source_context"), dict):
        return html_text
    sanitized_ctx = {**ctx, "source_label": sanitize_display_label(ctx.get("source_label"), "Prototype"), "app_label": sanitize_display_label(ctx.get("app_label"), "App")}
    ctx_json = json.dumps(sanitized_ctx).replace("</", "<\\/")
    snippet = f'\n<style id="ar-source-context-style">\n{_read_template("source_alignment.css")}\n</style>\n<script id="ar-source-context-script">\nwindow.__AUTO_REFINE_SOURCE_CTX__ = {ctx_json};\n{_read_template("source_alignment.js")}\n</script>\n'
    return html_text.replace("</body>", snippet + "</body>", 1) if "</body>" in html_text else html_text + snippet


def tarjan_sccs(nodes: list[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """Compute strongly connected components deterministically in Tarjan order."""
    node_set, idx_counter = set(nodes), 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal idx_counter
        indices[v] = lowlink[v] = idx_counter
        idx_counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w in node_set:
                if w not in indices:
                    strongconnect(w)
                    lowlink[v] = min(lowlink[v], lowlink[w])
                elif w in on_stack:
                    lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                on_stack.remove(w := stack.pop())
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for sid in nodes:
        if sid not in indices:
            strongconnect(sid)
    return sccs


def compute_layered_graph_layout(screens: list[dict[str, Any]], paths: list[dict[str, Any]], root_screen: str | None = None) -> dict[str, Any]:
    """Compute a 4-stage Sugiyama layered directed graph layout anchored at `root_screen`."""
    node_w, node_h, col_gap, row_gap, pad_x, pad_y = 196, 58, 84, 26, 48, 48
    col_step, row_step = node_w + col_gap, node_h + row_gap
    screen_meta: dict[str, dict[str, Any]] = {}
    appearance_order: list[str] = []

    def ensure_screen(sid: str, title: str | None = None) -> None:
        if sid:
            if sid not in screen_meta:
                screen_meta[sid] = {"screen_id": sid, "title": title or sid}
                appearance_order.append(sid)
            elif title and screen_meta[sid]["title"] == sid:
                screen_meta[sid]["title"] = title

    for s in screens:
        ensure_screen(str(s.get("screen_id") or ""), str(s.get("title") or s.get("screen_id") or ""))

    defect_counts: dict[str, int] = {}
    topo_map: dict[tuple[str, str], dict[str, Any]] = {}
    topo_order: list[tuple[str, str]] = []
    self_loop_map: dict[str, dict[str, Any]] = {}
    direct_entry_paths: dict[str, list[str]] = {}
    direct_entry_order: list[str] = []

    for p in paths:
        pid, entry, focus = str(p.get("path_id") or ""), str(p.get("entry_screen") or ""), str(p.get("focus_screen") or "")
        ensure_screen(entry)
        if p.get("direct_entry") and entry:
            if entry not in direct_entry_paths:
                direct_entry_paths[entry] = []
                direct_entry_order.append(entry)
            if pid and pid not in direct_entry_paths[entry]:
                direct_entry_paths[entry].append(pid)
        for st in p.get("steps") or []:
            u, v, act = str(st.get("from_screen") or ""), str(st.get("to_screen") or ""), str(st.get("action") or st.get("accessibility_target") or "navigate")
            ensure_screen(u)
            ensure_screen(v)
            if u and v:
                bucket = self_loop_map.setdefault(u, {"from": u, "to": u, "path_ids": [], "actions": []}) if u == v else topo_map.setdefault((u, v), {"from": u, "to": v, "edge_kind": "transition", "path_ids": [], "actions": []})
                if u != v and (u, v) not in topo_order:
                    topo_order.append((u, v))
                if pid and pid not in bucket["path_ids"]:
                    bucket["path_ids"].append(pid)
                if act and act not in bucket["actions"]:
                    bucket["actions"].append(act)
        for d in p.get("defects") or []:
            sc = str(d.get("scene_screen") or "").strip()
            if (target_sc := sc if sc in screen_meta else (focus if focus in screen_meta else entry)) in screen_meta:
                defect_counts[target_sc] = defect_counts.get(target_sc, 0) + 1

    if not appearance_order:
        return {"nodes": [], "edges": [], "width": 560, "height": 240}

    resolved_root = str(root_screen or "").strip()
    effective_root = resolved_root if resolved_root in screen_meta else (str(paths[0]["entry_screen"]) if paths and str(paths[0].get("entry_screen") or "") in screen_meta else appearance_order[0])

    solid_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for u, v in topo_order:
        solid_adj[u].append(v)
    solid_reachable, rq = {effective_root}, [effective_root]
    while rq:
        for nxt in solid_adj[rq.pop(0)]:
            if nxt not in solid_reachable:
                solid_reachable.add(nxt)
                rq.append(nxt)

    direct_order: list[tuple[str, str]] = []
    if non_solid := [sid for sid in appearance_order if sid not in solid_reachable]:
        sccs = tarjan_sccs(non_solid, solid_adj)
        comp_of = {sid: cid for cid, comp in enumerate(sccs) for sid in comp}
        comp_indeg = {cid: 0 for cid in range(len(sccs))}
        non_solid_set = set(non_solid)
        for u, v in topo_order:
            if u in non_solid_set and v in non_solid_set and comp_of[u] != comp_of[v]:
                comp_indeg[comp_of[v]] += 1
        app_rank_map, direct_rank_map = {s: i for i, s in enumerate(appearance_order)}, {s: i for i, s in enumerate(direct_entry_order)}
        for cid, comp in enumerate(sccs):
            if comp_indeg[cid] == 0:
                dc = [s for s in comp if s in direct_entry_paths]
                target_sid = min(dc, key=lambda s: direct_rank_map[s]) if dc else min(comp, key=lambda s: app_rank_map[s])
                if (pair := (effective_root, target_sid)) not in topo_map:
                    topo_map[pair] = {"from": effective_root, "to": target_sid, "edge_kind": "direct_entry", "path_ids": list(direct_entry_paths.get(target_sid) or []), "actions": ["Direct entry (skipped launch flow)"]}
                    direct_order.append(pair)

    all_edge_pairs = topo_order + direct_order
    raw_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    raw_indeg: dict[str, int] = {sid: 0 for sid in appearance_order}
    for u, v in all_edge_pairs:
        raw_adj[u].append(v)
        raw_indeg[v] += 1

    dfs_seeds = [effective_root]
    for cand in (*[s for s in appearance_order if raw_indeg[s] == 0], *[str(p.get("entry_screen") or "") for p in paths], *appearance_order):
        if cand and cand in screen_meta and cand not in dfs_seeds:
            dfs_seeds.append(cand)

    color, reversed_pairs = {sid: 0 for sid in appearance_order}, set()

    def dfs(u: str) -> None:
        color[u] = 1
        for v in raw_adj[u]:
            if color[v] == 1:
                reversed_pairs.add((u, v))
            elif color[v] == 0:
                dfs(v)
        color[u] = 2

    for seed in dfs_seeds:
        if color[seed] == 0:
            dfs(seed)

    dag_edges: list[tuple[str, str, tuple[str, str], bool]] = []
    dag_succs: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    dag_preds: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for pair in all_edge_pairs:
        is_rev = pair in reversed_pairs
        du, dv = (pair[1], pair[0]) if is_rev else pair
        if du != dv:
            dag_edges.append((du, dv, pair, is_rev))
            if dv not in dag_succs[du]:
                dag_succs[du].append(dv)
                dag_preds[dv].append(du)

    indeg = {sid: len(dag_preds[sid]) for sid in appearance_order}
    topo_seq: list[str] = []
    zero_q = [sid for sid in dfs_seeds if indeg[sid] == 0]
    while zero_q:
        topo_seq.append(u := zero_q.pop(0))
        for v in dag_succs[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                zero_q.append(v)

    layer_of = {sid: 0 for sid in appearance_order}
    for u in topo_seq:
        for v in dag_succs[u]:
            layer_of[v] = max(layer_of[v], layer_of[u] + 1)
    for u in reversed(topo_seq):
        if u != effective_root and not dag_preds[u] and dag_succs[u]:
            layer_of[u] = max(layer_of[u], min(layer_of[c] for c in dag_succs[u]) - 1)
    if (min_layer := min(layer_of.values())) != 0:
        for sid in layer_of:
            layer_of[sid] -= min_layer
    max_layer = max(layer_of.values())

    layer_items: dict[int, list[str]] = {l: [] for l in range(max_layer + 1)}
    for sid in appearance_order:
        layer_items[layer_of[sid]].append(sid)

    is_virtual: set[str] = set()
    edge_chains: list[dict[str, Any]] = []
    seg_next: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    seg_prev: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for e_idx, (du, dv, orig_pair, is_rev) in enumerate(dag_edges):
        lu, lv = layer_of[du], layer_of[dv]
        if lv <= lu:
            raise AssertionError(f"DAG edge {du} -> {dv} violated topological layer order ({lu} -> {lv})")
        chain = [du]
        for l in range(lu + 1, lv):
            vid = f"__v_{e_idx}_{l}"
            is_virtual.add(vid)
            layer_of[vid] = l
            layer_items[l].append(vid)
            seg_next[vid], seg_prev[vid] = [], []
            chain.append(vid)
        chain.append(dv)
        for a, b in zip(chain, chain[1:]):
            seg_next[a].append(b)
            seg_prev[b].append(a)
        edge_chains.append({"orig": orig_pair, "reversed": is_rev, "chain": chain})

    for _ in range(6):
        for l_range, n_offset, adj_map in ((range(1, max_layer + 1), -1, seg_prev), (range(max_layer - 1, -1, -1), 1, seg_next)):
            for l in l_range:
                nbr_pos = {nid: idx for idx, nid in enumerate(layer_items[l + n_offset])}
                cur_pos = {nid: idx for idx, nid in enumerate(layer_items[l])}
                layer_items[l].sort(key=lambda nid: (
                    (sum(nbrs) / len(nbrs)) if (nbrs := [nbr_pos[n] for n in adj_map.get(nid, []) if n in nbr_pos]) else float(cur_pos[nid]),
                    1 if nid in is_virtual else 0, cur_pos[nid],
                ))

    canvas_w = max(560, (max_layer + 1) * node_w + max(0, max_layer) * col_gap + 2 * pad_x)
    canvas_h = max(240, max(len(items) for items in layer_items.values()) * row_step - row_gap + 2 * pad_y)
    coords: dict[str, tuple[float, float]] = {}
    for l in range(max_layer + 1):
        items = layer_items[l]
        start_y = max(float(pad_y), (canvas_h - (len(items) * row_step - (row_gap if items else 0))) / 2.0)
        x = float(pad_x + l * col_step)
        for idx, nid in enumerate(items):
            coords[nid] = (x, start_y + idx * row_step)

    for l in range(1, max_layer + 1):
        if not (items := layer_items[l]):
            continue
        x = coords[items[0]][0]
        desired = [coords[preds[0]][1] if len(preds := seg_prev.get(nid, [])) == 1 and len(seg_next.get(preds[0], [])) == 1 else coords[nid][1] for nid in items]
        for i in range(1, len(desired)):
            desired[i] = max(desired[i], desired[i - 1] + row_step)
        if desired[-1] > (max_allowed := canvas_h - pad_y - node_h):
            desired = [y - (desired[-1] - max_allowed) for y in desired]
            for i in range(len(desired) - 2, -1, -1):
                desired[i] = min(desired[i], desired[i + 1] - row_step)
        for idx, nid in enumerate(items):
            y_val = max(float(pad_y), desired[idx])
            coords[nid] = (x, max(y_val, coords[items[idx - 1]][1] + row_step) if idx > 0 else y_val)

    canvas_h = max(canvas_h, int(round(max(coords[nid][1] + node_h for nid in coords) + pad_y)))

    def _ranked_path_ids(sid: str) -> list[str]:
        cands: list[tuple[tuple[int, int, int, int, int], str]] = []
        for p_idx, p in enumerate(paths):
            if not (pid := str(p.get("path_id") or "")):
                continue
            pe, pf, ps = str(p.get("entry_screen") or ""), str(p.get("focus_screen") or ""), list(p.get("steps") or [])
            touches = any(str(st.get("from_screen") or "") == sid or str(st.get("to_screen") or "") == sid for st in ps)
            has_def = any((str(d.get("scene_screen") or "").strip() or (pf or pe)) == sid for d in (p.get("defects") or []))
            if pe == sid or pf == sid or touches or has_def:
                last_to = str(ps[-1].get("to_screen") or "") if ps else ""
                cands.append(((0 if has_def else 1, 0 if pf == sid else 1, 0 if last_to == sid else 1, 0 if pe == sid else 1, p_idx), pid))
        return [pid for _, pid in sorted(cands, key=lambda item: item[0])]

    nodes_out = [
        {
            "screen_id": nid, "title": str(screen_meta[nid]["title"] or nid), "layer": l,
            "x": round(coords[nid][0], 1), "y": round(coords[nid][1], 1), "w": node_w, "h": node_h,
            "is_root": nid == effective_root, "defect_count": defect_counts.get(nid, 0), "path_ids": _ranked_path_ids(nid),
        }
        for l in range(max_layer + 1) for nid in layer_items[l] if nid not in is_virtual
    ]

    edges_out: list[dict[str, Any]] = []
    for item in edge_chains:
        orig_u, orig_v = item["orig"]
        info, is_rev = topo_map[(orig_u, orig_v)], bool(item["reversed"])
        chain = list(reversed(item["chain"])) if is_rev else item["chain"]
        if is_rev:
            ux, uy, vx, vy = *coords[orig_u], *coords[orig_v]
            y_arch = max(18.0, min(uy, vy) - 34.0)
            pts = [[round(ux + node_w * 0.5, 1), round(uy, 1)], [round(ux + node_w * 0.5, 1), round(y_arch, 1)], [round(vx + node_w * 0.5, 1), round(y_arch, 1)], [round(vx + node_w * 0.5, 1), round(vy, 1)]]
        else:
            pts = [[round(coords[nid][0] + (node_w if idx == 0 else (0 if idx == len(chain) - 1 else node_w * 0.5)), 1), round(coords[nid][1] + node_h * 0.5, 1)] for idx, nid in enumerate(chain)]
        edges_out.append({"from": orig_u, "to": orig_v, "edge_kind": str(info.get("edge_kind") or "transition"), "path_ids": list(info["path_ids"]), "action": info["actions"][0] if info["actions"] else "navigate", "reversed": is_rev, "points": pts})

    for u in appearance_order:
        if loop := self_loop_map.get(u):
            ux, uy = coords[u]
            y_top = round(max(12.0, uy - 26.0), 1)
            edges_out.append({
                "from": u, "to": u, "edge_kind": "self_loop", "path_ids": list(loop["path_ids"]),
                "action": loop["actions"][0] if loop["actions"] else "inspect", "reversed": True,
                "points": [[round(ux + node_w * 0.72, 1), round(uy, 1)], [round(ux + node_w * 0.85, 1), y_top], [round(ux + node_w * 0.28, 1), y_top], [round(ux + node_w * 0.28, 1), round(uy, 1)]],
            })

    return {"nodes": nodes_out, "edges": edges_out, "width": int(round(canvas_w)), "height": int(round(canvas_h))}


def find_repo_root(session_dir: str) -> str:
    """Locate repository root above `.auto-refine/` if present."""
    cur = os.path.abspath(session_dir)
    for _ in range(8):
        if os.path.basename(cur) == ".auto-refine":
            return os.path.dirname(cur)
        if (parent := os.path.dirname(cur)) == cur:
            break
        cur = parent
    return os.path.abspath(session_dir)


def probe_video_stream(video_path: str) -> dict[str, Any]:
    """Read width, height, and duration of primary video stream via ffprobe."""
    out = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,duration", "-show_entries", "format=duration", "-of", "json", video_path], text=True)
    payload = json.loads(out)
    if not (streams := payload.get("streams") or []):
        return {"width": 0, "height": 0, "duration": 0.0}
    s0 = streams[0]
    return {"width": int(s0.get("width") or 0), "height": int(s0.get("height") or 0), "duration": float(s0.get("duration") or (payload.get("format") or {}).get("duration") or 0.0)}


def _atomic_ffmpeg_write(dst_video: str, build_cmd: Any) -> str:
    """Run `ffmpeg` into a sibling temp MP4 and atomically replace `dst_video` on success."""
    dst_abs = os.path.abspath(dst_video)
    dst_dir = os.path.dirname(dst_abs)
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp_out = tempfile.mkstemp(dir=dst_dir, prefix=f".{os.path.basename(dst_abs)}.", suffix=".mp4")
    os.close(fd)
    try:
        subprocess.check_call(build_cmd(tmp_out))
        os.replace(tmp_out, dst_abs)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_out)
        raise
    return dst_video


def trim_or_transcode_clip(src_video: str, dst_video: str, start_sec: float | None = None, end_sec: float | None = None) -> str:
    """Trim and normalize a clip to browser-compatible H.264 MP4 with even dimensions."""
    cmd_prefix = ["ffmpeg", "-y", "-v", "error"]
    if start_sec is not None and start_sec > 0.0:
        cmd_prefix.extend(["-ss", f"{start_sec:.3f}"])
    cmd_prefix.extend(["-i", src_video])
    if end_sec is not None and end_sec > 0.0:
        if start_sec is not None and end_sec > start_sec:
            cmd_prefix.extend(["-t", f"{end_sec - start_sec:.3f}"])
        elif start_sec is None or start_sec <= 0.0:
            cmd_prefix.extend(["-t", f"{end_sec:.3f}"])
    cmd_prefix.extend(["-an", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"])
    return _atomic_ffmpeg_write(dst_video, lambda tmp_out: [*cmd_prefix, tmp_out])


def stitch_side_by_side(before_mp4: str, after_mp4: str, compare_mp4: str, gap_px: int = 8) -> str:
    """Create a synchronized side-by-side comparison MP4 using scale + pad + hstack."""
    info_b, info_a = probe_video_stream(before_mp4), probe_video_stream(after_mp4)
    target_h = max(2, min(720, max(info_b["height"], info_a["height"], 2)) & ~1)
    dur_b, dur_a = max(0.0, float(info_b["duration"])), max(0.0, float(info_a["duration"]))
    left_chain, right_chain = f"[0:v]fps=30,scale=-2:{target_h}", f"[1:v]fps=30,scale=-2:{target_h}"
    if dur_b > 0.0 and dur_a > 0.0 and abs(dur_b - dur_a) > 0.02:
        pad_filter = f",tpad=stop_mode=clone:stop_duration={abs(dur_a - dur_b) + 0.25:.3f}"
        if dur_b < dur_a:
            left_chain += pad_filter
        else:
            right_chain += pad_filter
    filter_complex = f"{left_chain},pad=iw+{gap_px}:ih:0:0:color=#27272a[left];{right_chain}[right];[left][right]hstack=inputs=2:shortest=1[outv]"

    return _atomic_ffmpeg_write(
        compare_mp4,
        lambda tmp_out: [
            "ffmpeg", "-y", "-v", "error", "-i", before_mp4, "-i", after_mp4, "-filter_complex", filter_complex, "-map", "[outv]",
            "-an", "-r", "30", "-video_track_timescale", "30000", "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.2",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", tmp_out,
        ],
    )


def compute_stitched_video_layout(before_mp4: str, after_mp4: str, gap_px: int = 8) -> dict[str, float] | None:
    """Compute exact normalized [0..1] Before/After pane offsets and widths for `compare.mp4`."""
    try:
        info_b, info_a = probe_video_stream(before_mp4), probe_video_stream(after_mp4)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    bw, bh, aw, ah = int(info_b.get("width") or 0), int(info_b.get("height") or 0), int(info_a.get("width") or 0), int(info_a.get("height") or 0)
    if min(bw, bh, aw, ah) <= 0:
        return None
    target_h = max(2, min(720, max(bh, ah, 2)) & ~1)
    left_w, right_w = max(2, int(round((target_h * bw / bh) / 2.0)) * 2), max(2, int(round((target_h * aw / ah) / 2.0)) * 2)
    total_w = float(left_w + gap_px + right_w)
    return {"before_x": 0.0, "before_w": round(left_w / total_w, 5), "after_x": round((left_w + gap_px) / total_w, 5), "after_w": round(right_w / total_w, 5)} if total_w > 0 else None


def safe_video_dimensions(video_path: str | None) -> list[int] | None:
    if not video_path or not os.path.isfile(video_path) or not shutil.which("ffprobe"):
        return None
    try:
        info = probe_video_stream(video_path)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    return [w, h] if (w > 0 and h > 0) else None


def _package_media_side(
    meta_obj: dict[str, Any], dst_dir: str, stem: str, session_dir: str, repo_root: str, out_dir: str,
    *, frame_key: str, transcode: bool, include_case_id: bool = False,
) -> tuple[dict[str, Any], str | None, str | None]:
    frame_dst = _copy_image_asset(_resolve_media_path(meta_obj.get(frame_key), session_dir, repo_root), dst_dir, stem)
    vid_src = _resolve_media_path(meta_obj.get("video"), session_dir, repo_root)
    vid_dst: str | None = None
    if vid_src:
        dst_mp4 = os.path.join(dst_dir, f"{stem}.mp4")
        if transcode:
            vid_dst = trim_or_transcode_clip(vid_src, dst_mp4, meta_obj.get("clip_start_sec"), meta_obj.get("clip_end_sec"))
        else:
            if os.path.abspath(vid_src) != os.path.abspath(dst_mp4):
                _atomic_copy_file(vid_src, dst_mp4)
            vid_dst = dst_mp4
    frame_dim = probe_image_dimensions(frame_dst) if frame_dst else None
    side: dict[str, Any] = {
        "frame_rel": _rel_path(frame_dst, out_dir), "frame_size": [frame_dim[0], frame_dim[1]] if frame_dim else None,
        "video_rel": _rel_path(vid_dst, out_dir), "video_size": safe_video_dimensions(vid_dst),
        "note": str(meta_obj.get("note") or ""), "run_dir": str(meta_obj.get("run_dir") or ""),
    }
    if include_case_id:
        side.update(case_id=str(meta_obj.get("case_id") or ""), recorded_at=str(meta_obj.get("recorded_at") or ""))
    return side, frame_dst, vid_dst


def package_snapshot_media(
    snapshot: dict[str, Any] | None, dst_dir: str, stem: str, session_dir: str, repo_root: str, out_dir: str, stitch_videos: bool,
) -> dict[str, Any] | None:
    if not snapshot:
        return None
    side, _, _ = _package_media_side(snapshot, dst_dir, stem, session_dir, repo_root, out_dir, frame_key="overview_frame", transcode=bool(stitch_videos and shutil.which("ffmpeg")), include_case_id=True)
    return side


def _load_comparable_rgb_grids(before_path: str | None, after_path: str | None) -> tuple[int, int, bytes, bytes] | None:
    if not before_path or not after_path or not (os.path.isfile(before_path) and os.path.isfile(after_path)) or not shutil.which("ffmpeg"):
        return None
    dim_b, dim_a = probe_image_dimensions(before_path), probe_image_dimensions(after_path)
    if not dim_b or not dim_a:
        return None
    ar_b, ar_a = dim_b[0] / max(1, dim_b[1]), dim_a[0] / max(1, dim_a[1])
    if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
        return None
    w, h = 120, max(32, min(160, int(round(120 * dim_b[1] / max(1, dim_b[0])))))
    decoded: list[bytes] = []
    for img_path in (before_path, after_path):
        try:
            raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", img_path, "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
        except (OSError, subprocess.SubprocessError):
            return None
        if len(raw) < w * h * 3:
            return None
        decoded.append(raw)
    return (w, h, decoded[0], decoded[1])


def frames_visually_differ(before_path: str | None, after_path: str | None) -> bool:
    """Return True when baseline and final entrance images show real content changes."""
    if not before_path or not after_path or not (os.path.isfile(before_path) and os.path.isfile(after_path)):
        return False
    try:
        if os.path.getsize(before_path) == os.path.getsize(after_path):
            with open(before_path, "rb") as fb, open(after_path, "rb") as fa:
                if fb.read() == fa.read():
                    return False
    except OSError:
        return False
    if (grids := _load_comparable_rgb_grids(before_path, after_path)) is None:
        return True
    w, h, rgb_b, rgb_a = grids
    status_rows, status_changed, body_changed = max(1, int(h * 0.04)), 0, 0
    for y in range(h):
        for x in range(w):
            i = (y * w + x) * 3
            if abs(rgb_b[i] - rgb_a[i]) + abs(rgb_b[i + 1] - rgb_a[i + 1]) + abs(rgb_b[i + 2] - rgb_a[i + 2]) > 36:
                if y < status_rows:
                    status_changed += 1
                else:
                    body_changed += 1
    return False if body_changed == 0 else (((body_changed + status_changed) / float(w * h)) >= 0.005)


def detect_diff_annotations(before_path: str, after_path: str) -> list[dict[str, Any]]:
    """Detect localized pixel-diff bounding boxes between matching Before/After images."""
    if (grids := _load_comparable_rgb_grids(before_path, after_path)) is None:
        return []
    w, h, rgb_b, rgb_a = grids
    grid = [[1 if abs(rgb_b[(y * w + x) * 3] - rgb_a[(y * w + x) * 3]) + abs(rgb_b[(y * w + x) * 3 + 1] - rgb_a[(y * w + x) * 3 + 1]) + abs(rgb_b[(y * w + x) * 3 + 2] - rgb_a[(y * w + x) * 3 + 2]) > 48 else 0 for x in range(w)] for y in range(h)]
    vis = [[False] * w for _ in range(h)]
    candidates: list[tuple[int, float, float, float, float]] = []
    for y in range(h):
        for x in range(w):
            if not grid[y][x] or vis[y][x]:
                continue
            stack, vis[y][x] = [(x, y)], True
            x0 = x1 = x
            y0 = y1 = y
            cnt = 0
            while stack:
                cx, cy = stack.pop()
                cnt += 1
                x0, x1, y0, y1 = min(x0, cx), max(x1, cx), min(y0, cy), max(y1, cy)
                for ny in range(max(0, cy - 3), min(h, cy + 4)):
                    for nx in range(max(0, cx - 3), min(w, cx + 4)):
                        if grid[ny][nx] and not vis[ny][nx]:
                            vis[ny][nx] = True
                            stack.append((nx, ny))
            if cnt >= 8 and (((x1 - x0 + 1) * (y1 - y0 + 1)) / float(w * h)) <= 0.65:
                nx0, ny0 = max(0.0, (x0 / float(w)) - 0.015), max(0.0, (y0 / float(h)) - 0.015)
                nx1, ny1 = min(1.0, ((x1 + 1) / float(w)) + 0.015), min(1.0, ((y1 + 1) / float(h)) + 0.015)
                candidates.append((cnt, nx0, ny0, max(0.01, nx1 - nx0), max(0.01, ny1 - ny0)))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [
        {"x": round(nx, 4), "y": round(ny, 4), "w": round(nw, 4), "h": round(nh, 4), "label": f"Pixel diff #{idx}", "side": "both", "source": "diff", "auto_detected": True}
        for idx, (_cnt, nx, ny, nw, nh) in enumerate(candidates[:3], start=1)
    ]


def package_defect_media(
    defect: dict[str, Any], path_id: str, session_dir: str, repo_root: str, out_dir: str, stitch_videos: bool,
) -> dict[str, Any]:
    defect_id = str(defect["defect_id"])
    dst_dir = os.path.join(out_dir, "media", path_id, defect_id)
    transcode_motion = bool(stitch_videos and shutil.which("ffmpeg") and shutil.which("ffprobe") and defect.get("category") == "motion")
    before_side, b_frame_dst, b_vid_dst = _package_media_side(defect.get("before") or {}, dst_dir, "before", session_dir, repo_root, out_dir, frame_key="frame", transcode=transcode_motion)
    after_side, a_frame_dst, a_vid_dst = _package_media_side(defect.get("after") or {}, dst_dir, "after", session_dir, repo_root, out_dir, frame_key="frame", transcode=transcode_motion)

    cmp_vid_dst = cmp_vid_layout = None
    if transcode_motion and b_vid_dst and a_vid_dst:
        cmp_vid_dst = stitch_side_by_side(b_vid_dst, a_vid_dst, os.path.join(dst_dir, "compare.mp4"))
        cmp_vid_layout = compute_stitched_video_layout(b_vid_dst, a_vid_dst)

    raw_anns = defect.get("annotations")
    audit_anns = [{**ann, "source": "audit", "auto_detected": False} for ann in normalize_annotations(raw_anns)] if isinstance(raw_anns, list) and raw_anns else []
    diff_anns = detect_diff_annotations(b_frame_dst, a_frame_dst) if (b_frame_dst and a_frame_dst) else []
    return {
        "defect_id": defect_id, "path_id": path_id, "scene_screen": str(defect.get("scene_screen") or ""),
        "step_index": defect.get("step_index"), "title": str(defect.get("title") or defect_id),
        "category": str(defect.get("category") or "static"), "severity": str(defect.get("severity") or "medium"),
        "status": str(defect.get("status") or "open"), "what_changed": list(defect.get("what_changed") or []),
        "fix_summary": str(defect.get("fix_summary") or ""), "changed_files": list(defect.get("changed_files") or []),
        "annotations": audit_anns + diff_anns, "before": before_side, "after": after_side,
        "compare_video_rel": _rel_path(cmp_vid_dst, out_dir), "compare_video_size": safe_video_dimensions(cmp_vid_dst),
        "compare_video_layout": cmp_vid_layout, "round_id": str(defect.get("round_id") or "").strip() or None,
        "wave": defect.get("wave") if isinstance(defect.get("wave"), int) else None,
    }


def render_summary_markdown(model: dict[str, Any]) -> str:
    stats = model["stats"]
    lines = [
        f"# {sanitize_display_label(model.get('app_name') or 'Application', 'Application')} — Before / After Comparison Summary", "",
        f"- **Session:** `{model.get('session_id') or ''}`",
        *(["- **Platform:** " + model["platform"]] if model.get("platform") else []),
        *(["- **Root Screen:** `" + model["root_screen"] + "`"] if model.get("root_screen") else []),
        "- **Interactive Offline Report:** [index.html](index.html)",
        f"- **Exploration Path Coverage:** {stats['paths_passed']} / {stats['paths_total']} passed ({stats['screens_total']} screens mapped)",
        f"- **Resolved Issues:** {stats['defects_fixed']} / {stats['defects_total']} fixed ({stats['defects_static']} static, {stats['defects_motion']} motion)",
        *([f"- **Refinement Rounds:** {stats['rounds_total']} total ({stats.get('rounds_refined', 0)} refined)"] if stats.get("rounds_total", 0) > 0 else []),
        "",
    ]

    if model.get("rounds"):
        lines.extend(["## Refinement Rounds", "", "| Round | Wave | Path(s) | Status | Fixed Issues |", "| --- | --- | --- | --- | --- |"])
        path_titles = {p["path_id"]: p["title"] for p in model["paths"]}
        for r in model["rounds"]:
            wave_cell = (f"Wave {r['wave']} (`{r['commit']}`)" if r.get("commit") else f"Wave {r['wave']}") if r.get("wave") else "—"
            p_labels = [f"{escape_markdown_cell(path_titles.get(pid, pid))} (`{escape_markdown_cell(pid)}`)" for pid in (r.get("path_ids") or [])]
            fix_cell = f"{r['defects_fixed']}/{r['defects_total']}" if r["defects_total"] > 0 else "Clean pass"
            lines.append(f"| {escape_markdown_cell(r['label'])} (`{escape_markdown_cell(r['round_id'])}`) | {wave_cell} | {', '.join(p_labels) if p_labels else '—'} | {escape_markdown_cell(r['status'])} | {fix_cell} |")
        lines.append("")

    if src_md := render_markdown_sections(model):
        lines.extend([src_md.strip(), ""])

    lines.extend(["## Exploration Path Coverage", "", "| Path | Priority | Status | Fixed Issues | Entrance Overview |", "| --- | --- | --- | --- | --- |"])
    src_ctx = model.get("source_context")
    src_ent_lbl = sanitize_display_label((src_ctx or {}).get("source_label"), "Source") if isinstance(src_ctx, dict) else "Source"
    for p in model["paths"]:
        fixed_cnt = sum(1 for d in p["defects"] if d["status"] == "fixed")
        src_rel = (p.get("source_reference") or {}).get("frame_rel") if isinstance(p.get("source_reference"), dict) else None
        base_rel, fin_rel = (p["baseline"].get("frame_rel") if p.get("baseline") else None), (p["final"].get("frame_rel") if p.get("final") else None)
        ent_parts = ([f"[{escape_markdown_cell(src_ent_lbl)}]({src_rel})"] if src_rel else [])
        if p.get("entrance_changed") and base_rel and fin_rel:
            ent_parts.append(f"[Before]({base_rel}) / [After]({fin_rel})")
        elif fin_rel or base_rel:
            ent_parts.append(f"[Scene]({fin_rel or base_rel})")
        lines.append(f"| {escape_markdown_cell(p['title'])} (`{escape_markdown_cell(p['path_id'])}`) | {escape_markdown_cell(p['priority'])} | {escape_markdown_cell(p['status'])} | {fixed_cnt}/{len(p['defects'])} | {' · '.join(ent_parts) if ent_parts else '—'} |")

    lines.extend(["", "## All Fixed & Tracked Issues", ""])
    all_defects = [{**d, "path_title": p["title"]} for p in model["paths"] for d in p["defects"]]
    if not all_defects:
        lines.append("No visual or motion defects were recorded in this session.")
    else:
        for d in all_defects:
            cat_label = "Motion & Transition" if d["category"] == "motion" else "Static Layout"
            lines.extend([
                f"### [{d['status'].upper()}] {d['title']} (`{d['defect_id']}`)", "",
                f"- **Exploration Path:** {d['path_title']} (`{d['path_id']}`)",
                *([f"- **Scene:** `{d['scene_screen']}`"] if d["scene_screen"] else []),
                f"- **Category / Severity:** {cat_label} / {d['severity']}",
            ])
            if d.get("what_changed"):
                lines.extend(["- **What Changed:**", *(f"  - {b}" for b in d["what_changed"])])
            else:
                lines.extend(f"- **{lbl}:** {d[sk]['note']}" for sk, lbl in (("before", "Before"), ("after", "After")) if d[sk]["note"])
            if d["fix_summary"]:
                lines.append(f"- **Technical Change:** {d['fix_summary']}")
            if d["changed_files"]:
                lines.append(f"- **Changed Files:** {', '.join(f'`{f}`' for f in d['changed_files'])}")
            lines.append("")
            if d["compare_video_rel"]:
                lines.append(f"- **Side-by-Side Motion Clip:** [compare.mp4]({d['compare_video_rel']})")
            elif d["before"]["video_rel"] or d["after"]["video_rel"]:
                vparts = [f"[{lbl}]({d[sk]['video_rel']})" for sk, lbl in (("before", "Before Clip"), ("after", "After Clip")) if d[sk]["video_rel"]]
                lines.append(f"- **Motion Clips:** {' | '.join(vparts)}")
            if d["before"]["frame_rel"] or d["after"]["frame_rel"]:
                if three_way := (render_defect_three_way_table(d, src_ctx["source_label"]) if isinstance(src_ctx, dict) else None):
                    lines.extend(three_way)
                else:
                    b_cell = f"![Before]({d['before']['frame_rel']})" if d["before"]["frame_rel"] else "_No frame_"
                    a_cell = f"![After]({d['after']['frame_rel']})" if d["after"]["frame_rel"] else "_No frame_"
                    lines.extend(["", "| Before | After |", "| --- | --- |", f"| {b_cell} | {a_cell} |"])
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_offline_html(model: dict[str, Any]) -> str:
    """Render 100% offline self-contained interactive HTML comparison report from static templates."""
    if "graph_layout" not in model:
        model = {**model, "graph_layout": compute_layered_graph_layout(list(model.get("screens") or []), list(model.get("paths") or []), root_screen=str(model.get("root_screen") or "") or None)}
    app_title = sanitize_display_label(model.get("app_name") or "Auto Refine", "Auto Refine")
    return (
        _read_template("report.html")
        .replace("{{TITLE_ESCAPED}}", html.escape(f"{app_title} — Before / After Comparison Report"), 1)
        .replace("/*__REPORT_CSS__*/", _read_template("report.css"), 1)
        .replace("/*__REPORT_JS__*/", _read_template("report.js"), 1)
        .replace("{{PAYLOAD_JSON}}", json.dumps(model, ensure_ascii=False).replace("</", "<\\/"), 1)
    )


def write_latest_pointer(pointer_path: str, index_html_path: str) -> str:
    """Write a 100% offline relative HTML redirect at `.auto-refine/latest-report.html`."""
    pointer_abs = os.path.abspath(pointer_path)
    os.makedirs(os.path.dirname(pointer_abs), exist_ok=True)
    rel_target = _rel_path(os.path.abspath(index_html_path), os.path.dirname(pointer_abs)) or ""
    escaped = html.escape(rel_target)
    content = (
        f'<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="UTF-8" />\n'
        f'<meta http-equiv="refresh" content="0; url={escaped}" />\n<title>Latest Auto-Refine Comparison Report</title>\n</head>\n'
        f'<body>\n<p>Redirecting to <a href="{escaped}">{escaped}</a>...</p>\n'
        f'<script>window.location.replace({json.dumps(rel_target)});</script>\n</body>\n</html>\n'
    )
    tmp_path = f"{pointer_abs}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp_path, pointer_abs)
    return pointer_abs


def build_report(
    session_dir: str, map_path: str | None = None, out_dir: str | None = None,
    latest_pointer: str | None = None, stitch_videos: bool = True, include_raw_instructions: bool = False,
) -> dict[str, Any]:
    """Build self-contained offline Before/After comparison report for `session_dir`."""
    session_abs = os.path.abspath(session_dir)
    resolved_map = os.path.abspath(map_path) if map_path else os.path.join(session_abs, "exploration_map.json")
    if not os.path.isfile(resolved_map):
        raise FileNotFoundError(f"Missing exploration_map.json: {resolved_map}")
    resolved_out = os.path.abspath(out_dir) if out_dir else os.path.join(session_abs, "report")
    os.makedirs(os.path.join(resolved_out, "media"), exist_ok=True)

    raw_map = load_map(resolved_map)
    if not (diag := validate_map(resolved_map))["valid"]:
        raise ValueError("Invalid exploration_map.json (single-root validation failed): " + "; ".join(diag["errors"]))
    projected = project_v2_session_for_report(session_abs, raw_map)
    root_screen, repo_root = str(projected["root_screen"] or ""), find_repo_root(session_abs)

    packaged_paths: list[dict[str, Any]] = []
    for p in projected.get("paths", []):
        pid = str(p["path_id"])
        path_media_dir = os.path.join(resolved_out, "media", pid)
        base_pkg = package_snapshot_media(p.get("baseline"), path_media_dir, "baseline", session_abs, repo_root, resolved_out, stitch_videos)
        fin_pkg = package_snapshot_media(p.get("final"), path_media_dir, "final", session_abs, repo_root, resolved_out, stitch_videos)
        pkg_defects = [package_defect_media(d, pid, session_abs, repo_root, resolved_out, stitch_videos) for d in p.get("defects", [])]
        base_file = os.path.join(resolved_out, base_pkg["frame_rel"]) if (base_pkg and base_pkg.get("frame_rel")) else None
        fin_file = os.path.join(resolved_out, fin_pkg["frame_rel"]) if (fin_pkg and fin_pkg.get("frame_rel")) else None
        entrance_changed = frames_visually_differ(base_file, fin_file)
        packaged_paths.append({
            "path_id": pid, "title": str(p.get("title") or pid), "priority": str(p.get("priority") or "P1"),
            "status": str(p.get("status") or "pending"), "entry_screen": str(p.get("entry_screen") or ""),
            "focus_screen": str(p.get("focus_screen") or ""), "direct_entry": bool(p.get("direct_entry", False)),
            "conditions": dict(p.get("conditions") or {}), "tags": list(p.get("tags") or []),
            "discovery_source": str(p.get("discovery_source") or "accessibility_tree"), "steps": list(p.get("steps") or []),
            "baseline": base_pkg, "final": fin_pkg, "entrance_changed": entrance_changed,
            "entrance_annotations": detect_diff_annotations(base_file, fin_file) if (entrance_changed and base_file and fin_file) else [],
            "defects": pkg_defects,
        })

    all_defects = [d for p in packaged_paths for d in p["defects"]]
    motion_defects = sum(1 for d in all_defects if d["category"] == "motion")
    source_context = package_source_context(session_dir=session_abs, raw_map=projected, packaged_paths=packaged_paths, repo_root=repo_root, out_dir=resolved_out, include_raw_instructions=include_raw_instructions)
    packaged_media_files = sum(len(files) for _, _, files in os.walk(os.path.join(resolved_out, "media")))
    packaged_rounds, rounds_explicit = reconstruct_session_rounds(session_abs, projected, packaged_paths)
    display_profile = resolve_session_display_profile(session_abs, projected, packaged_paths)
    screens = list(projected.get("screens") or [])
    graph_layout = compute_layered_graph_layout(screens, packaged_paths, root_screen=root_screen or None)
    if len(graph_layout["nodes"]) != len(screens):
        raise AssertionError(f"Graph layout node count ({len(graph_layout['nodes'])}) != screens_total ({len(screens)}).")

    model: dict[str, Any] = {
        "session_id": projected.get("session_id") or os.path.basename(session_abs),
        "app_name": sanitize_display_label(projected.get("app_name") or "Application", "Application"),
        "platform": projected.get("platform") or "", "root_screen": root_screen,
        "discovery_sources": list(projected.get("discovery_sources") or []), "generated_at": utc_now_iso(),
        "device_display": display_profile, "screens": screens, "paths": packaged_paths, "rounds": packaged_rounds,
        "rounds_explicit": rounds_explicit, "graph_layout": graph_layout,
        "stats": {
            "screens_total": len(screens), "paths_total": len(packaged_paths),
            "paths_passed": sum(1 for p in packaged_paths if p["status"] == "passed"),
            "defects_total": len(all_defects), "defects_fixed": sum(1 for d in all_defects if d["status"] == "fixed"),
            "defects_static": len(all_defects) - motion_defects, "defects_motion": motion_defects,
            "rounds_total": len(packaged_rounds), "rounds_refined": sum(1 for r in packaged_rounds if r.get("refined")),
            "packaged_media_files": packaged_media_files,
        },
    }
    if source_context is not None:
        model["source_context"] = source_context

    index_path, summary_path, manifest_path = (os.path.join(resolved_out, fn) for fn in ("index.html", "summary.md", "manifest.json"))
    for path, content in ((index_path, inject_source_html(render_offline_html(model), model)), (summary_path, render_summary_markdown(model))):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
    save_json(manifest_path, {"session_id": model["session_id"], "report_dir": resolved_out, "index_html": index_path, "summary_md": summary_path, "stats": model["stats"]})
    write_session_manifest(session_abs)

    ptr_target = latest_pointer or (os.path.abspath(os.path.join(session_abs, "..", "..", "latest-report.html")) if os.path.basename(os.path.dirname(session_abs)) == "runs" else None)
    resolved_pointer = write_latest_pointer(ptr_target, index_path) if ptr_target else None
    return {"index_html": index_path, "summary_md": summary_path, "manifest_json": manifest_path, "latest_pointer": resolved_pointer, "stats": model["stats"]}
