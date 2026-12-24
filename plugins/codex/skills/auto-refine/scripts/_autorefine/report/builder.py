"""Offline Before/After comparison report builder, v2 projection, graph layout, and media packaging (Layer 4)."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
from typing import Any

from _autorefine.capture.probe import resolve_simulator_display_profile
from _autorefine.common import is_real_image_file, load_json, utc_now_iso
from _autorefine.common.primitives import probe_image_dimensions
from _autorefine.ledger import load_defects, normalize_annotations, summarize_behaviors
from _autorefine.map import ENTRY_NODE_ID, extract_capture_settled_frame, load_map, validate_map
from _autorefine.session import evaluate_session_completion, resolve_baseline_path, write_session_manifest

# --- report/display_profile.py ---

KNOWN_DISPLAY_SPECS: dict[tuple[int, int], tuple[str, float, float, str]] = {
    (1320, 2868): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1290, 2796): ("iPhone Pro Max", 460.0, 3.0, "phone"),
    (1284, 2778): ("iPhone Plus / Pro Max", 458.0, 3.0, "phone"),
    (1260, 2736): ("iPhone Air", 460.0, 3.0, "phone"),
    (1206, 2622): ("iPhone Pro", 460.0, 3.0, "phone"),
    (1179, 2556): ("iPhone", 460.0, 3.0, "phone"),
    (1170, 2532): ("iPhone", 460.0, 3.0, "phone"),
    (1080, 2340): ("iPhone mini", 476.0, 3.0, "phone"),
    (1242, 2688): ("iPhone Max", 458.0, 3.0, "phone"),
    (1125, 2436): ("iPhone X / XS", 458.0, 3.0, "phone"),
    (828, 1792): ("iPhone 11 / XR", 326.0, 2.0, "phone"),
    (750, 1334): ("iPhone SE", 326.0, 2.0, "phone"),
    (2064, 2752): ("iPad Pro 13-inch", 264.0, 2.0, "tablet"),
    (2048, 2732): ("iPad Pro 12.9-inch", 264.0, 2.0, "tablet"),
    (1668, 2420): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1668, 2388): ("iPad Pro 11-inch", 264.0, 2.0, "tablet"),
    (1640, 2360): ("iPad Air", 264.0, 2.0, "tablet"),
    (1620, 2160): ("iPad", 264.0, 2.0, "tablet"),
    (1488, 2266): ("iPad mini", 326.0, 2.0, "tablet"),
}


def infer_display_profile_from_dimensions(
    width_px: int,
    height_px: int,
    platform: str = "",
) -> dict[str, Any]:
    """Infer physical screen size and PPI from pixel dimensions and platform."""
    w = max(1, int(width_px))
    h = max(1, int(height_px))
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
        if max(w, h) >= 1600:
            name, ppi, scale, form_factor = ("macOS Display", 220.0, 2.0, "desktop")
        else:
            name, ppi, scale, form_factor = ("Desktop Window", 110.0, 1.0, "desktop")
        source = "platform_heuristic"

    return {
        "device_name": name,
        "width_px": w,
        "height_px": h,
        "scale": scale,
        "ppi": ppi,
        "physical_width_mm": round((w / ppi) * 25.4, 2),
        "physical_height_mm": round((h / ppi) * 25.4, 2),
        "form_factor": form_factor,
        "source": source,
    }


def resolve_session_display_profile(
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve physical device display metadata from recordings or captured frame sizes."""
    candidate_metas: list[str] = []
    seen_metas: set[str] = set()

    def _collect_from_run_dir(run_dir_raw: str | None) -> None:
        if not run_dir_raw:
            return
        run_abs = run_dir_raw if os.path.isabs(run_dir_raw) else os.path.abspath(os.path.join(session_dir, run_dir_raw))
        cases_dir = os.path.join(run_abs, "cases")
        if not os.path.isdir(cases_dir):
            return
        for entry in sorted(os.listdir(cases_dir)):
            mpath = os.path.join(cases_dir, entry, "recording_meta.json")
            if os.path.isfile(mpath) and mpath not in seen_metas:
                seen_metas.add(mpath)
                candidate_metas.append(mpath)

    for p in raw_map.get("paths", []):
        for key in ("baseline", "final"):
            _collect_from_run_dir((p.get(key) or {}).get("run_dir"))
        for d in p.get("defects", []):
            for key in ("before", "after"):
                _collect_from_run_dir((d.get(key) or {}).get("run_dir"))

    if os.path.isdir(session_dir):
        for entry in sorted(os.listdir(session_dir)):
            if entry.startswith("run-"):
                _collect_from_run_dir(os.path.join(session_dir, entry))

    fallback_udid: str | None = None
    for mpath in candidate_metas:
        try:
            with open(mpath, "r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        disp = meta.get("device_display")
        if isinstance(disp, dict) and disp.get("physical_width_mm") and disp.get("physical_height_mm"):
            return disp
        if not fallback_udid and isinstance(meta.get("udid"), str) and meta["udid"].strip():
            fallback_udid = meta["udid"].strip()

    if fallback_udid:
        try:
            resolved = resolve_simulator_display_profile(fallback_udid)
            if resolved is not None:
                return resolved
        except Exception:
            pass

    for p in packaged_paths:
        for key in ("final", "baseline"):
            snap = p.get(key) or {}
            dim = snap.get("frame_size") or snap.get("video_size")
            if isinstance(dim, list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                return infer_display_profile_from_dimensions(dim[0], dim[1], str(raw_map.get("platform") or ""))
        for d in p.get("defects", []):
            for key in ("after", "before"):
                ev = d.get(key) or {}
                dim = ev.get("frame_size") or ev.get("video_size")
                if isinstance(dim, list) and len(dim) == 2 and dim[0] > 0 and dim[1] > 0:
                    return infer_display_profile_from_dimensions(dim[0], dim[1], str(raw_map.get("platform") or ""))
    return None


# --- report/v2_projection.py ---

def _capture_to_snapshot(capture: Any, *, fallback_note: str = "") -> dict[str, Any] | None:
    if capture is None:
        return None
    if isinstance(capture, str) and capture.strip():
        return {"overview_frame": capture.strip(), "video": None, "note": fallback_note, "case_id": "", "run_dir": ""}
    if isinstance(capture, dict):
        frame = extract_capture_settled_frame(capture)
        video = str(capture.get("video") or "").strip() or None
        if not frame and not video:
            return None
        return {
            "overview_frame": frame,
            "video": video,
            "note": str(capture.get("note") or fallback_note),
            "case_id": str(capture.get("case_id") or ""),
            "run_dir": str(capture.get("run_dir") or ""),
        }
    return None


def _normalize_defect_for_report(defect: dict[str, Any], primary_screen: str) -> dict[str, Any]:
    before_obj = dict(defect.get("before") or {})
    after_obj = dict(defect.get("after") or {})
    merged_anns: list[dict[str, Any]] = []
    if isinstance(defect.get("annotations"), list):
        merged_anns.extend(normalize_annotations(defect["annotations"], default_side="both"))
    if isinstance(before_obj.get("annotations"), list):
        merged_anns.extend(normalize_annotations(before_obj["annotations"], default_side="before"))
    if isinstance(after_obj.get("annotations"), list):
        merged_anns.extend(normalize_annotations(after_obj["annotations"], default_side="after"))

    out: dict[str, Any] = {
        "defect_id": str(defect.get("defect_id") or ""),
        "title": str(defect.get("title") or defect.get("defect_id") or ""),
        "category": str(defect.get("category") or "static"),
        "severity": str(defect.get("severity") or "medium"),
        "status": str(defect.get("status") or "open"),
        "scene_screen": primary_screen,
        "step_index": 1,
        "node_ids": list(defect.get("node_ids") or []),
        "edge_ids": list(defect.get("edge_ids") or []),
        "behavior_ids": list(defect.get("behavior_ids") or []),
        "before": before_obj,
        "after": after_obj,
        "annotations": merged_anns,
        "what_changed": list(defect.get("what_changed") or []),
        "fix_summary": str(defect.get("fix_summary") or ""),
        "changed_files": list(defect.get("changed_files") or []),
        "round_id": defect.get("round_id"),
        "wave": defect.get("wave"),
    }
    if defect.get("source_frame"):
        out["source_reference"] = {
            "frame": str(defect["source_frame"]),
            "note": str(defect.get("source_note") or ""),
        }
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
    if kind == "dataset_change":
        return f"Dataset: {edge.get('dataset_id') or to_screen}"
    return str(edge.get("id") or to_screen)


def project_v2_session_for_report(session_dir: str, raw_map: dict[str, Any]) -> dict[str, Any]:
    """Project `exploration_map.json` v2 + `defects.json` + `brief.json` into screen-collapsed report inputs."""
    session_abs = os.path.abspath(session_dir)
    brief_path = os.path.join(session_abs, "brief.json")
    defects_path = os.path.join(session_abs, "defects.json")
    state_path = os.path.join(session_abs, "state.json")

    brief = load_json(brief_path) if os.path.isfile(brief_path) else {}
    state = load_json(state_path) if os.path.isfile(state_path) else {}
    defects = load_defects(defects_path) if os.path.isfile(defects_path) else []

    dest = brief.get("destination") or {}
    app_name = str(dest.get("name") or dest.get("target") or state.get("app_name") or "Application")
    platform = str(dest.get("platform") or state.get("platform") or "")

    nodes_by_id: dict[str, dict[str, Any]] = {}
    screens_by_id: dict[str, dict[str, Any]] = {
        ENTRY_NODE_ID: {
            "screen_id": ENTRY_NODE_ID,
            "title": "Entry",
            "description": "Permanent virtual launch entry point.",
            "accessibility_summary": "",
            "sample_frame": None,
        }
    }
    for node in raw_map.get("nodes") or []:
        if not isinstance(node, dict) or not node.get("id"):
            continue
        nid = str(node["id"])
        nodes_by_id[nid] = node
        if nid == ENTRY_NODE_ID:
            continue
        screen = str(node.get("screen") or nid)
        if screen not in screens_by_id:
            screens_by_id[screen] = {
                "screen_id": screen,
                "title": str(node.get("title") or screen.replace("_", " ").replace("-", " ").title()),
                "description": "",
                "accessibility_summary": "",
                "sample_frame": None,
            }

    edges = [e for e in (raw_map.get("edges") or []) if isinstance(e, dict) and e.get("id")]

    # Assign each defect to its primary edge (first matching edge_id, or first edge reaching a node_id, else first edge)
    defects_by_edge: dict[str, list[dict[str, Any]]] = {}
    edge_ids_set = {str(e["id"]) for e in edges}
    incoming_edge_by_node: dict[str, str] = {}
    for edge in edges:
        to_nid = str(edge.get("to") or "")
        if to_nid and to_nid not in incoming_edge_by_node:
            incoming_edge_by_node[to_nid] = str(edge["id"])

    fallback_edge_id = str(edges[0]["id"]) if edges else ""
    for d in defects:
        d_edges = [str(eid) for eid in (d.get("edge_ids") or []) if str(eid) in edge_ids_set]
        d_nodes = [str(nid) for nid in (d.get("node_ids") or []) if str(nid) in nodes_by_id]
        target_eid = d_edges[0] if d_edges else ""
        if not target_eid:
            for nid in d_nodes:
                if nid in incoming_edge_by_node:
                    target_eid = incoming_edge_by_node[nid]
                    break
        if not target_eid:
            target_eid = fallback_edge_id
        primary_screen = ""
        if d_nodes:
            primary_screen = str((nodes_by_id.get(d_nodes[0]) or {}).get("screen") or "")
        elif target_eid:
            te = next((e for e in edges if str(e["id"]) == target_eid), None)
            if te:
                primary_screen = str((nodes_by_id.get(str(te.get("to") or "")) or {}).get("screen") or "")
        if target_eid:
            defects_by_edge.setdefault(target_eid, []).append(_normalize_defect_for_report(d, primary_screen))

    projected_paths: list[dict[str, Any]] = []
    for edge in edges:
        eid = str(edge["id"])
        from_nid = str(edge.get("from") or ENTRY_NODE_ID)
        to_nid = str(edge.get("to") or ENTRY_NODE_ID)
        from_node = nodes_by_id.get(from_nid) or {}
        to_node = nodes_by_id.get(to_nid) or {}
        from_screen = ENTRY_NODE_ID if from_nid == ENTRY_NODE_ID else str(from_node.get("screen") or from_nid)
        to_screen = ENTRY_NODE_ID if to_nid == ENTRY_NODE_ID else str(to_node.get("screen") or to_nid)
        title = _edge_display_title(edge, to_screen)
        conditions = dict(to_node.get("environment") or {})
        if to_node.get("dataset_id"):
            conditions["dataset_id"] = to_node["dataset_id"]

        surface = edge.get("surface") if isinstance(edge.get("surface"), dict) else {}
        step = {
            "step_index": 1,
            "from_screen": from_screen,
            "to_screen": to_screen,
            "action": title,
            "accessibility_target": str(surface.get("target") or ""),
            "expected_outcome": "",
        }
        projected_paths.append(
            {
                "path_id": eid,
                "title": title,
                "priority": "P0" if edge.get("kind") == "launch" else "P1",
                "status": str(edge.get("status") or "pending"),
                "entry_screen": from_screen,
                "focus_screen": to_screen,
                "direct_entry": False,
                "discovery_source": str(surface.get("kind") or edge.get("kind") or "accessibility"),
                "conditions": conditions,
                "tags": [str(edge.get("kind") or "ui_action")],
                "steps": [step],
                "baseline": _capture_to_snapshot(edge.get("initial_capture")),
                "final": _capture_to_snapshot(edge.get("final_capture")),
                "source_reference": _capture_to_snapshot(edge.get("source_capture")),
                "defects": defects_by_edge.get(eid, []),
            }
        )

    return {
        "session_id": os.path.basename(session_abs),
        "app_name": app_name,
        "platform": platform,
        "root_screen": ENTRY_NODE_ID,
        "discovery_sources": ["accessibility_tree", "responder_chain", "environment"],
        "screens": list(screens_by_id.values()),
        "paths": projected_paths,
        "rounds": list(state.get("rounds") or []),
    }


# --- report/rounds_reconstructor.py ---

_RUN_TOKEN_RE = re.compile(r"(?:^|[/\\])(run-[1-9][0-9]*)(?:$|[/\\])", re.IGNORECASE)
_RUN_INLINE_RE = re.compile(r"\b(run-[1-9][0-9]*)\b", re.IGNORECASE)


def extract_run_tokens(*values: Any) -> list[str]:
    """Extract normalized `run-<N>` tokens from frame/video/run_dir strings."""
    found: list[str] = []
    for raw in values:
        if not raw:
            continue
        text = str(raw).strip()
        if not text:
            continue
        for regex in (_RUN_TOKEN_RE, _RUN_INLINE_RE):
            for match in regex.finditer(text):
                tok = match.group(1).lower()
                if tok not in found:
                    found.append(tok)
    return found


def run_token_number(tok: str) -> int:
    m = re.match(r"^run-([1-9][0-9]*)$", tok)
    return int(m.group(1)) if m else 0


def parse_iso_utc(raw: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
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


def normalize_report_round_status(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("pass", "passed"):
        return "passed"
    if s in ("fail", "failed"):
        return "failed"
    if s in ("in_progress", "deferred"):
        return s
    return "passed"


def reconstruct_session_rounds(
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Reconstruct per-round isolated metadata across `state.json` and `exploration_map.json`."""
    state_data: dict[str, Any] = {}
    state_path = os.path.join(session_dir, "state.json")
    if os.path.isfile(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                state_data = loaded
        except (OSError, ValueError):
            state_data = {}

    wave_commits: dict[int, str] = {}
    round_to_wave: dict[str, int] = {}
    for w_entry in state_data.get("waves") or []:
        if isinstance(w_entry, dict):
            w_num = w_entry.get("wave")
            if isinstance(w_num, int) and w_num > 0:
                wave_commits[w_num] = str(w_entry.get("commit") or "").strip()
                for rid in w_entry.get("rounds") or []:
                    r_clean = str(rid or "").strip()
                    if r_clean and r_clean not in round_to_wave:
                        round_to_wave[r_clean] = w_num

    known_pids = {p["path_id"] for p in packaged_paths}
    round_map: dict[str, dict[str, Any]] = {}

    def _ensure_round_rec(rid: str) -> dict[str, Any]:
        if rid not in round_map:
            round_map[rid] = {
                "round_id": rid,
                "round_index": None,
                "wave": round_to_wave.get(rid),
                "status": "passed",
                "duration_sec": None,
                "recorded_at": "",
                "notes": "",
                "path_ids": [],
                "defect_ids": [],
                "run_tokens": [],
            }
        return round_map[rid]

    for sr in state_data.get("rounds") or []:
        if not isinstance(sr, dict):
            continue
        rid = str(sr.get("round_id") or "").strip()
        if not rid:
            continue
        rec = _ensure_round_rec(rid)
        if isinstance(sr.get("wave"), int) and sr["wave"] > 0:
            rec["wave"] = sr["wave"]
        rec["status"] = normalize_report_round_status(sr.get("status"))
        dur = sr.get("total_duration_sec") if sr.get("total_duration_sec") is not None else sr.get("duration_sec")
        if dur is not None:
            try:
                rec["duration_sec"] = round(float(dur), 2)
            except (TypeError, ValueError):
                pass
        if sr.get("recorded_at"):
            rec["recorded_at"] = str(sr["recorded_at"]).strip()
        if sr.get("notes"):
            rec["notes"] = str(sr["notes"]).strip()
        spid = str(sr.get("path_id") or "").strip()
        if spid and spid in known_pids and spid not in rec["path_ids"]:
            rec["path_ids"].append(spid)
        for did in sr.get("defect_ids") or []:
            dclean = str(did or "").strip()
            if dclean and dclean not in rec["defect_ids"]:
                rec["defect_ids"].append(dclean)
        for tok in extract_run_tokens(*(sr.get("audited_frames") or []), sr.get("run_dir")):
            if tok not in rec["run_tokens"]:
                rec["run_tokens"].append(tok)

    for mr in raw_map.get("rounds") or []:
        if not isinstance(mr, dict):
            continue
        rid = str(mr.get("round_id") or "").strip()
        if not rid:
            continue
        rec = _ensure_round_rec(rid)
        if isinstance(mr.get("round_index"), int) and mr["round_index"] > 0:
            rec["round_index"] = mr["round_index"]
        if isinstance(mr.get("wave"), int) and mr["wave"] > 0:
            rec["wave"] = mr["wave"]
        if mr.get("status"):
            rec["status"] = normalize_report_round_status(mr.get("status"))
        if mr.get("duration_sec") is not None and rec["duration_sec"] is None:
            try:
                rec["duration_sec"] = round(float(mr["duration_sec"]), 2)
            except (TypeError, ValueError):
                pass
        if mr.get("recorded_at") and not rec["recorded_at"]:
            rec["recorded_at"] = str(mr["recorded_at"]).strip()
        if mr.get("notes") and not rec["notes"]:
            rec["notes"] = str(mr["notes"]).strip()
        for cand_pid in [mr.get("path_id"), *(mr.get("path_ids") or [])]:
            cp = str(cand_pid or "").strip()
            if cp and cp in known_pids and cp not in rec["path_ids"]:
                rec["path_ids"].append(cp)
        for did in mr.get("defect_ids") or []:
            dclean = str(did or "").strip()
            if dclean and dclean not in rec["defect_ids"]:
                rec["defect_ids"].append(dclean)
        for tok in extract_run_tokens(mr.get("run_dir")):
            if tok not in rec["run_tokens"]:
                rec["run_tokens"].append(tok)

    raw_paths = raw_map.get("paths") or []
    for rp in raw_paths:
        if not isinstance(rp, dict):
            continue
        rpid = str(rp.get("path_id") or "").strip()
        for snap_key in ("baseline", "final"):
            snap = rp.get(snap_key)
            if isinstance(snap, dict) and str(snap.get("round_id") or "").strip():
                rec = _ensure_round_rec(str(snap["round_id"]).strip())
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)
        for rd in rp.get("defects") or []:
            if isinstance(rd, dict) and str(rd.get("round_id") or "").strip():
                rec = _ensure_round_rec(str(rd["round_id"]).strip())
                if isinstance(rd.get("wave"), int) and rd["wave"] > 0 and not rec["wave"]:
                    rec["wave"] = rd["wave"]
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)

    raw_path_by_id = {str(rp.get("path_id") or ""): rp for rp in raw_paths if isinstance(rp, dict) and rp.get("path_id")}
    pkg_path_by_id = {p["path_id"]: p for p in packaged_paths}

    if not round_map:
        defect_run_nums: list[int] = []
        for rp in raw_paths:
            if not isinstance(rp, dict):
                continue
            for rd in rp.get("defects") or []:
                if isinstance(rd, dict):
                    a_obj, b_obj = rd.get("after") or {}, rd.get("before") or {}
                    toks = extract_run_tokens(
                        a_obj.get("frame"), a_obj.get("video"), a_obj.get("run_dir"),
                        b_obj.get("frame"), b_obj.get("video"), b_obj.get("run_dir"),
                    )
                    if toks:
                        defect_run_nums.append(run_token_number(toks[0]))

        distinct_runs = sorted({n for n in defect_run_nums if n > 0})
        if len(distinct_runs) >= 2:
            for idx, rnum in enumerate(distinct_runs, start=1):
                rec = _ensure_round_rec(f"round_{idx:02d}")
                rec["round_index"] = idx
                rec["run_tokens"].append(f"run-{rnum}")
            rounds_explicit = True
        else:
            out_rounds: list[dict[str, Any]] = []
            for idx, pkg_p in enumerate(packaged_paths, start=1):
                rid, label = f"round_{idx:02d}", f"Round {idx}"
                d_keys: list[str] = []
                fixed_cnt = 0
                for pkg_d in pkg_p.get("defects") or []:
                    pkg_d.update(round_id=rid, round_index=idx, round_label=label)
                    d_keys.append(f"{pkg_p['path_id']}::{pkg_d['defect_id']}")
                    if pkg_d.get("status") == "fixed":
                        fixed_cnt += 1
                out_rounds.append(
                    {
                        "round_id": rid,
                        "round_index": idx,
                        "label": label,
                        "wave": None,
                        "commit": "",
                        "status": pkg_p.get("status") if pkg_p.get("status") in ("passed", "in_progress", "deferred") else "passed",
                        "duration_sec": None,
                        "recorded_at": "",
                        "notes": "",
                        "path_ids": [pkg_p["path_id"]],
                        "primary_path_id": pkg_p["path_id"],
                        "defect_ids": [k.split("::", 1)[1] for k in d_keys if "::" in k],
                        "defect_keys": d_keys,
                        "defects_total": len(d_keys),
                        "defects_fixed": fixed_cnt,
                        "refined": len(d_keys) > 0,
                        "run_dirs": [],
                    }
                )
            return (out_rounds, len(out_rounds) > 1)
    else:
        rounds_explicit = True

    round_list = list(round_map.values())
    for pos, rec in enumerate(round_list, start=1):
        if not rec["round_index"]:
            m_num = re.search(r"0*([1-9][0-9]*)$", rec["round_id"])
            rec["round_index"] = int(m_num.group(1)) if m_num else pos
        rec["_recorded_dt"] = parse_iso_utc(rec.get("recorded_at"))
        rec["defect_keys"] = []

    dated_rounds = sorted([r for r in round_list if r["_recorded_dt"] is not None], key=lambda r: r["_recorded_dt"])

    for pkg_p in packaged_paths:
        pid = pkg_p["path_id"]
        rp = raw_path_by_id.get(pid) or {}
        raw_defects_by_id = {
            str(rd.get("defect_id") or ""): rd
            for rd in (rp.get("defects") or [])
            if isinstance(rd, dict) and rd.get("defect_id")
        }
        for pkg_d in pkg_p.get("defects") or []:
            did = pkg_d["defect_id"]
            rd = raw_defects_by_id.get(did) or {}
            chosen: dict[str, Any] | None = None

            explicit_rid = str(rd.get("round_id") or pkg_d.get("round_id") or "").strip()
            if explicit_rid and explicit_rid in round_map:
                chosen = round_map[explicit_rid]
            if chosen is None:
                chosen = next((c for c in round_list if did in c["defect_ids"] and (not c["path_ids"] or pid in c["path_ids"])), None)
                if chosen is None:
                    chosen = next((c for c in round_list if did in c["defect_ids"]), None)
            if chosen is None:
                a_obj, b_obj = rd.get("after") or {}, rd.get("before") or {}
                for tok_set in (
                    set(extract_run_tokens(a_obj.get("frame"), a_obj.get("video"), a_obj.get("run_dir"))),
                    set(extract_run_tokens(b_obj.get("frame"), b_obj.get("video"), b_obj.get("run_dir"))),
                ):
                    if tok_set:
                        matches = [c for c in round_list if tok_set.intersection(c["run_tokens"])]
                        if matches:
                            pid_matches = [c for c in matches if pid in c["path_ids"]]
                            chosen = pid_matches[0] if pid_matches else matches[0]
                            break
            if chosen is None and dated_rounds:
                d_dt = parse_iso_utc(rd.get("updated_at") or rd.get("created_at"))
                if d_dt is not None:
                    tol = dt.timedelta(seconds=15)
                    chosen = next((c for c in dated_rounds if d_dt <= c["_recorded_dt"] + tol), dated_rounds[-1])
            if chosen is None:
                chosen = next((c for c in round_list if pid in c["path_ids"]), round_list[-1] if round_list else None)

            if chosen is not None:
                d_key = f"{pid}::{did}"
                if d_key not in chosen["defect_keys"]:
                    chosen["defect_keys"].append(d_key)
                if pid not in chosen["path_ids"]:
                    chosen["path_ids"].append(pid)
                pkg_d["round_id"] = chosen["round_id"]

    for idx, rec in enumerate(round_list):
        if rec["path_ids"]:
            continue
        r_toks = set(rec["run_tokens"])
        if r_toks:
            for pid, rp in raw_path_by_id.items():
                b_snap, f_snap = rp.get("baseline") or {}, rp.get("final") or {}
                p_toks = set(
                    extract_run_tokens(
                        b_snap.get("run_dir"), b_snap.get("overview_frame"),
                        f_snap.get("run_dir"), f_snap.get("overview_frame"),
                    )
                )
                if r_toks.intersection(p_toks) and pid not in rec["path_ids"]:
                    rec["path_ids"].append(pid)
        if not rec["path_ids"] and rec["notes"]:
            notes_low = rec["notes"].lower()
            for pkg_item in packaged_paths:
                cand_id = pkg_item["path_id"]
                if cand_id.lower() in notes_low and cand_id not in rec["path_ids"]:
                    rec["path_ids"].append(cand_id)
        if not rec["path_ids"] and rec["_recorded_dt"] is not None:
            prev_dt = round_list[idx - 1]["_recorded_dt"] if idx > 0 else None
            upper_dt = rec["_recorded_dt"] + dt.timedelta(seconds=15)
            for pid, rp in raw_path_by_id.items():
                for snap_key in ("baseline", "final"):
                    snap_dt = parse_iso_utc((rp.get(snap_key) or {}).get("recorded_at"))
                    if snap_dt is not None and snap_dt <= upper_dt and (prev_dt is None or snap_dt > prev_dt):
                        if pid not in rec["path_ids"]:
                            rec["path_ids"].append(pid)
        if not rec["path_ids"] and len(packaged_paths) == 1:
            rec["path_ids"].append(packaged_paths[0]["path_id"])

    defect_lookup = {f"{p['path_id']}::{d['defect_id']}": d for p in packaged_paths for d in (p.get("defects") or [])}
    used_indices: set[int] = set()
    packaged_rounds: list[dict[str, Any]] = []
    for seq_num, rec in enumerate(round_list, start=1):
        r_idx = int(rec["round_index"] or seq_num)
        if r_idx in used_indices:
            r_idx = seq_num
        used_indices.add(r_idx)
        label = f"Round {r_idx}"
        w_num = rec["wave"] if isinstance(rec.get("wave"), int) else None
        commit_sha = wave_commits.get(w_num, "") if w_num is not None else ""

        fixed_cnt = 0
        for d_key in rec["defect_keys"]:
            d_obj = defect_lookup.get(d_key)
            if d_obj is not None:
                d_obj.update(round_id=rec["round_id"], round_index=r_idx, round_label=label)
                if w_num is not None and d_obj.get("wave") is None:
                    d_obj["wave"] = w_num
                if d_obj.get("status") == "fixed":
                    fixed_cnt += 1

        primary_pid = rec["path_ids"][0] if rec["path_ids"] else (packaged_paths[0]["path_id"] if packaged_paths else "")
        packaged_rounds.append(
            {
                "round_id": rec["round_id"],
                "round_index": r_idx,
                "label": label,
                "wave": w_num,
                "commit": commit_sha,
                "status": rec["status"],
                "duration_sec": rec["duration_sec"],
                "recorded_at": rec["recorded_at"],
                "notes": rec["notes"],
                "path_ids": list(rec["path_ids"]),
                "primary_path_id": primary_pid if primary_pid in pkg_path_by_id else "",
                "defect_ids": [k.split("::", 1)[1] for k in rec["defect_keys"] if "::" in k],
                "defect_keys": list(rec["defect_keys"]),
                "defects_total": len(rec["defect_keys"]),
                "defects_fixed": fixed_cnt,
                "refined": len(rec["defect_keys"]) > 0,
                "run_dirs": list(rec["run_tokens"]),
            }
        )

    return (packaged_rounds, rounds_explicit)


# --- report/source_alignment.py ---

TEMPLATES_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "templates"))
_INTERNAL_SOURCE_RE = re.compile(r"\bsource[\s_-]*(?:artifact|entry)\b|^source$", re.IGNORECASE)
_INTERNAL_DEST_RE = re.compile(r"\bdestination[\s_-]*(?:app|project)\b|^destination$", re.IGNORECASE)


def sanitize_display_label(raw: Any, fallback: str) -> str:
    """Strip raw internal source/destination schema identifiers from user-facing labels."""
    text = str(raw or "").strip()
    if text.lower().startswith("your "):
        text = text[5:].strip()
    text = _INTERNAL_SOURCE_RE.sub("Prototype", text)
    text = _INTERNAL_DEST_RE.sub("App", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return fallback
    return text[0].upper() + text[1:]


def escape_markdown_cell(raw: Any) -> str:
    """Escape pipes and collapse newlines so multi-line text stays on a single Markdown table row."""
    s = str(raw if raw is not None else "")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = "<br>".join(part.strip() for part in s.split("\n"))
    return s.replace("|", "\\|")


def _resolve_path(raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
    if not raw_path:
        return None
    for cand in (raw_path, os.path.join(session_dir, raw_path), os.path.join(repo_root, raw_path)):
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return None


def _copy_frame(src_path: str | None, dst_dir: str, stem: str, out_dir: str) -> str | None:
    if not src_path or not os.path.isfile(src_path) or not is_real_image_file(src_path):
        return None
    os.makedirs(dst_dir, exist_ok=True)
    ext = os.path.splitext(src_path)[1].lower() or ".png"
    dst = os.path.join(dst_dir, f"{stem}{ext}")
    shutil.copy2(src_path, dst)
    return os.path.relpath(dst, out_dir).replace(os.sep, "/")


def _load_baseline_divergences(session_dir: str, brief: dict[str, Any] | None, repo_root: str) -> list[dict[str, Any]]:
    candidates: list[str] = []
    manifest_path = os.path.join(session_dir, "manifest.json")
    if os.path.isfile(manifest_path):
        try:
            ref = str((load_json(manifest_path) or {}).get("baseline_ref") or "").strip()
            if ref:
                candidates.append(ref if os.path.isabs(ref) else os.path.join(repo_root, ref))
        except (OSError, ValueError):
            pass
    if isinstance(brief, dict):
        dest = brief.get("destination") or {}
        proj = str(dest.get("project_path") or "")
        tgt = str(dest.get("target") or dest.get("name") or "")
        plat = str(dest.get("platform") or "")
        if proj and tgt and plat:
            candidates.append(resolve_baseline_path(proj, tgt, plat))
    for cand in candidates:
        if os.path.isfile(cand):
            try:
                data = load_json(cand)
                return [d for d in (data.get("divergences") or []) if isinstance(d, dict)]
            except (OSError, ValueError):
                continue
    return []


def package_source_context(
    *,
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
    repo_root: str,
    out_dir: str,
    include_raw_instructions: bool = False,
) -> dict[str, Any] | None:
    """Package source reference frames, observed behaviors, and committed baseline divergences."""
    brief_path = os.path.join(session_dir, "brief.json")
    behaviors_path = os.path.join(session_dir, "behaviors.json")
    brief: dict[str, Any] | None = load_json(brief_path) if os.path.isfile(brief_path) else None

    beh_summary = summarize_behaviors(behaviors_path)
    beh_items: list[dict[str, Any]] = []
    if os.path.isfile(behaviors_path):
        beh_items = list((load_json(behaviors_path).get("behaviors") or []))

    divergences = _load_baseline_divergences(session_dir, brief, repo_root)

    raw_paths_by_id = {
        str(p.get("path_id")): p for p in (raw_map.get("paths") or []) if isinstance(p, dict) and p.get("path_id")
    }
    any_source_media = False
    for pkg_p in packaged_paths:
        pid = pkg_p["path_id"]
        raw_p = raw_paths_by_id.get(pid) or {}
        src_snap = raw_p.get("source_reference")
        if isinstance(src_snap, dict) and src_snap.get("overview_frame"):
            src_abs = _resolve_path(str(src_snap.get("overview_frame")), session_dir, repo_root)
            rel = _copy_frame(src_abs, os.path.join(out_dir, "media", pid), "source_reference", out_dir)
            if rel:
                pkg_p["source_reference"] = {"frame_rel": rel, "note": str(src_snap.get("note") or "")}
                any_source_media = True

        raw_defs_by_id = {
            str(d.get("defect_id")): d for d in (raw_p.get("defects") or []) if isinstance(d, dict) and d.get("defect_id")
        }
        for pkg_d in pkg_p.get("defects") or []:
            did = pkg_d["defect_id"]
            raw_d = raw_defs_by_id.get(did) or {}
            d_src = raw_d.get("source_reference")
            if isinstance(d_src, dict) and d_src.get("frame"):
                src_abs = _resolve_path(str(d_src.get("frame")), session_dir, repo_root)
                rel = _copy_frame(src_abs, os.path.join(out_dir, "media", pid, did), "source_reference", out_dir)
                if rel:
                    pkg_d["source_reference"] = {"frame_rel": rel, "note": str(d_src.get("note") or "")}
                    any_source_media = True

    source = (brief or {}).get("source") or {}
    destination = (brief or {}).get("destination") or {}
    has_distinct_source = bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype")
    has_behaviors = bool(beh_summary and beh_summary.get("total", 0) > 0)

    if not (has_distinct_source or has_behaviors or divergences or any_source_media):
        return None

    source_label = sanitize_display_label(
        "Prototype" if source.get("kind") == "prototype" else "Source Product",
        "Prototype",
    )
    app_label = sanitize_display_label(
        destination.get("name") or destination.get("target") or raw_map.get("app_name") or "App",
        "App",
    )
    if isinstance(beh_summary, dict):
        beh_summary = {**beh_summary, "source_label": source_label, "app_label": app_label}

    raw_instructions = [
        str(i.get("quote"))
        for i in ((brief or {}).get("instructions") or [])
        if isinstance(i, dict) and str(i.get("quote") or "").strip()
    ]
    publish_quotes = bool(include_raw_instructions or (brief or {}).get("publish_raw_instructions"))
    guidelines = [
        {
            "title": str(g.get("title") or ""),
            "url": str(g.get("url") or ""),
            "platform": str(g.get("platform") or ""),
            "version": str(g.get("version") or ""),
            "retrieved_at": str(g.get("retrieved_at") or ""),
        }
        for g in ((brief or {}).get("guidelines") or [])
        if isinstance(g, dict)
    ]

    auth_comp = evaluate_session_completion(session_dir)
    completion_status = str(auth_comp.get("completion_status") or "in_progress")

    return {
        "source_label": source_label,
        "app_label": app_label,
        "source_sha256": source.get("sha256"),
        "instruction_count": len(raw_instructions),
        "instructions": raw_instructions if publish_quotes else [],
        "guidelines": guidelines,
        "completion_status": completion_status,
        "behavior_summary": beh_summary,
        "behaviors": beh_items,
        "divergences": divergences,
    }


def _status_badge_label(completion_status: str) -> str:
    if completion_status == "complete":
        return "COMPLETE"
    if completion_status == "in_progress":
        return "IN PROGRESS"
    return "INCOMPLETE"


def render_markdown_sections(model: dict[str, Any]) -> str:
    """Render Markdown summary blocks for source alignment, behaviors, and back-port items."""
    ctx = model.get("source_context")
    if not isinstance(ctx, dict):
        return ""

    src_lbl = sanitize_display_label(ctx.get("source_label"), "Prototype")
    app_lbl = sanitize_display_label(ctx.get("app_label"), "App")
    lines: list[str] = ["", f"## {src_lbl} Alignment & Observed Behaviors", ""]

    status_badge = _status_badge_label(str(ctx.get("completion_status") or "incomplete"))
    lines.append(f"- **Session Completion Status:** `{status_badge}`")
    if ctx.get("source_sha256"):
        lines.append(f"- **Locked {src_lbl} SHA-256:** `{ctx['source_sha256'][:16]}…`")

    beh_sum = ctx.get("behavior_summary")
    if isinstance(beh_sum, dict) and beh_sum.get("total", 0) > 0:
        lines.append(
            f"- **Observed Behaviors Implemented:** {beh_sum['implemented_count']} / {beh_sum['total']} "
            f"({beh_sum['remaining_count']} remaining)"
        )
        ja = beh_sum.get("judge_agreement") or {}
        if ja.get("agreement_rate") is not None:
            pct = round(float(ja["agreement_rate"]) * 100.0, 1)
            lines.append(
                f"- **Two-Judge Agreement:** {pct}% ({ja['initial_agreements']}/{ja['judged_with_two_judges']})"
            )

    if ctx.get("instructions"):
        lines.append("- **Instructions (verbatim):**")
        for q in ctx["instructions"]:
            lines.append(f'  - "{q}"')
    elif ctx.get("instruction_count"):
        lines.append(
            f"- **Recorded User Instructions:** {ctx['instruction_count']} entry(s) stored in `brief.json` "
            "(omitted from network report by default)"
        )

    behaviors = ctx.get("behaviors") or []
    if behaviors:
        lines.append("")
        lines.append(
            f"| Behavior | Given / When | Observed in {escape_markdown_cell(src_lbl)} | "
            f"Observed in {escape_markdown_cell(app_lbl)} | Status |"
        )
        lines.append("| --- | --- | --- | --- | --- |")
        for b in behaviors:
            if not isinstance(b, dict):
                continue
            app_obs = ((b.get("app_observation") or {}).get("then_app")) or "—"
            gw = f"Given {b.get('given', '')} When {b.get('when', '')}"
            title_cell = f"{escape_markdown_cell(b.get('title', b.get('behavior_id')))} (`{escape_markdown_cell(b.get('behavior_id'))}`)"
            lines.append(
                f"| {title_cell} | {escape_markdown_cell(gw)} | "
                f"{escape_markdown_cell(b.get('then_source', ''))} | "
                f"{escape_markdown_cell(app_obs)} | `{escape_markdown_cell(b.get('status', 'pending'))}` |"
            )

    divs = ctx.get("divergences") or []
    if divs:
        lines.append("")
        lines.append(f"### App-Only Fixes & {src_lbl} Back-Port List")
        lines.append("")
        for d in divs:
            edge_part = f" (`{d.get('edge_id')}`)" if d.get("edge_id") else ""
            lines.append(
                f"- **`{d.get('divergence_id')}`**{edge_part}: {d.get('summary')} "
                f"— **Back-port:** {d.get('backport_suggestion')}"
            )

    lines.append("")
    return "\n".join(lines)


def render_defect_three_way_table(defect: dict[str, Any], source_label: str) -> list[str] | None:
    """Return 3-column Markdown table lines when a defect includes a source reference frame."""
    src_ref = defect.get("source_reference")
    if not isinstance(src_ref, dict) or not src_ref.get("frame_rel"):
        return None
    clean_lbl = escape_markdown_cell(sanitize_display_label(source_label, "Prototype"))
    s_cell = f"![{clean_lbl}]({src_ref['frame_rel']})"
    b_cell = f"![App Before]({defect['before']['frame_rel']})" if defect["before"]["frame_rel"] else "_No frame_"
    a_cell = f"![App After]({defect['after']['frame_rel']})" if defect["after"]["frame_rel"] else "_No frame_"
    return ["", f"| {clean_lbl} | App Before | App After |", "| --- | --- | --- |", f"| {s_cell} | {b_cell} | {a_cell} |"]


def inject_source_html(html_text: str, model: dict[str, Any]) -> str:
    """Inject static `source_alignment.{css,js}` + sanitized `source_context` JSON when present."""
    ctx = model.get("source_context")
    if not isinstance(ctx, dict):
        return html_text

    with open(os.path.join(TEMPLATES_DIR, "source_alignment.css"), "r", encoding="utf-8") as fh:
        css_body = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "source_alignment.js"), "r", encoding="utf-8") as fh:
        js_body = fh.read()

    sanitized_ctx = {
        **ctx,
        "source_label": sanitize_display_label(ctx.get("source_label"), "Prototype"),
        "app_label": sanitize_display_label(ctx.get("app_label"), "App"),
    }
    ctx_json = json.dumps(sanitized_ctx).replace("</", "<\\/")
    snippet = (
        f'\n<style id="ar-source-context-style">\n{css_body}\n</style>\n'
        f'<script id="ar-source-context-script">\n'
        f"window.__AUTO_REFINE_SOURCE_CTX__ = {ctx_json};\n"
        f"{js_body}\n"
        f"</script>\n"
    )
    if "</body>" in html_text:
        return html_text.replace("</body>", snippet + "</body>", 1)
    return html_text + snippet


# --- report/graph_layout.py ---

def tarjan_sccs(nodes: list[str], adj: dict[str, list[str]]) -> list[list[str]]:
    """Compute strongly connected components deterministically in Tarjan order."""
    node_set = set(nodes)
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[list[str]] = []

    def strongconnect(v: str) -> None:
        nonlocal index_counter
        indices[v] = index_counter
        lowlink[v] = index_counter
        index_counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj.get(v, ()):
            if w not in node_set:
                continue
            if w not in indices:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], indices[w])
        if lowlink[v] == indices[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            sccs.append(comp)

    for sid in nodes:
        if sid not in indices:
            strongconnect(sid)
    return sccs


def compute_layered_graph_layout(
    screens: list[dict[str, Any]],
    paths: list[dict[str, Any]],
    root_screen: str | None = None,
) -> dict[str, Any]:
    """Compute a 4-stage Sugiyama layered directed graph layout anchored at `root_screen`."""
    node_w, node_h = 196, 58
    col_gap, row_gap = 84, 26
    col_step, row_step = node_w + col_gap, node_h + row_gap
    pad_x, pad_y = 48, 48

    screen_meta: dict[str, dict[str, Any]] = {}
    appearance_order: list[str] = []

    def ensure_screen(sid: str, title: str | None = None) -> None:
        if not sid:
            return
        if sid not in screen_meta:
            screen_meta[sid] = {"screen_id": sid, "title": title or sid}
            appearance_order.append(sid)
        elif title and screen_meta[sid].get("title") == sid:
            screen_meta[sid]["title"] = title

    for s in screens:
        sid = str(s.get("screen_id") or "")
        if sid:
            ensure_screen(sid, str(s.get("title") or sid))

    defect_counts: dict[str, int] = {}
    topo_map: dict[tuple[str, str], dict[str, Any]] = {}
    topo_order: list[tuple[str, str]] = []
    self_loop_map: dict[str, dict[str, Any]] = {}
    direct_entry_paths_by_entry: dict[str, list[str]] = {}
    direct_entry_order: list[str] = []

    for p in paths:
        pid = str(p.get("path_id") or "")
        entry = str(p.get("entry_screen") or "")
        focus = str(p.get("focus_screen") or "")
        if entry:
            ensure_screen(entry)
        if p.get("direct_entry") and entry:
            if entry not in direct_entry_paths_by_entry:
                direct_entry_paths_by_entry[entry] = []
                direct_entry_order.append(entry)
            if pid and pid not in direct_entry_paths_by_entry[entry]:
                direct_entry_paths_by_entry[entry].append(pid)

        for st in p.get("steps") or []:
            u = str(st.get("from_screen") or "")
            v = str(st.get("to_screen") or "")
            act = str(st.get("action") or st.get("accessibility_target") or "navigate")
            if u:
                ensure_screen(u)
            if v:
                ensure_screen(v)
            if u and v:
                if u == v:
                    if u not in self_loop_map:
                        self_loop_map[u] = {"from": u, "to": u, "path_ids": [], "actions": []}
                    if pid and pid not in self_loop_map[u]["path_ids"]:
                        self_loop_map[u]["path_ids"].append(pid)
                    if act and act not in self_loop_map[u]["actions"]:
                        self_loop_map[u]["actions"].append(act)
                else:
                    pair = (u, v)
                    if pair not in topo_map:
                        topo_map[pair] = {"from": u, "to": v, "edge_kind": "transition", "path_ids": [], "actions": []}
                        topo_order.append(pair)
                    if pid and pid not in topo_map[pair]["path_ids"]:
                        topo_map[pair]["path_ids"].append(pid)
                    if act and act not in topo_map[pair]["actions"]:
                        topo_map[pair]["actions"].append(act)

        for d in p.get("defects") or []:
            sc = str(d.get("scene_screen") or "").strip()
            target_sc = sc if sc in screen_meta else (focus if focus in screen_meta else entry)
            if target_sc in screen_meta:
                defect_counts[target_sc] = defect_counts.get(target_sc, 0) + 1

    if not appearance_order:
        return {"nodes": [], "edges": [], "width": 560, "height": 240}

    resolved_root = str(root_screen or "").strip()
    if resolved_root and resolved_root in screen_meta:
        effective_root = resolved_root
    elif paths and str(paths[0].get("entry_screen") or "") in screen_meta:
        effective_root = str(paths[0]["entry_screen"])
    else:
        effective_root = appearance_order[0]

    solid_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    for u, v in topo_order:
        solid_adj[u].append(v)

    solid_reachable: set[str] = {effective_root}
    rq: list[str] = [effective_root]
    while rq:
        cur = rq.pop(0)
        for nxt in solid_adj[cur]:
            if nxt not in solid_reachable:
                solid_reachable.add(nxt)
                rq.append(nxt)

    non_solid = [sid for sid in appearance_order if sid not in solid_reachable]
    direct_order: list[tuple[str, str]] = []
    if non_solid:
        sccs = tarjan_sccs(non_solid, solid_adj)
        comp_of = {sid: cid for cid, comp in enumerate(sccs) for sid in comp}
        comp_indeg = {cid: 0 for cid in range(len(sccs))}
        non_solid_set = set(non_solid)
        for u, v in topo_order:
            if u in non_solid_set and v in non_solid_set and comp_of[u] != comp_of[v]:
                comp_indeg[comp_of[v]] += 1

        app_rank_map = {sid: idx for idx, sid in enumerate(appearance_order)}
        direct_rank_map = {sid: idx for idx, sid in enumerate(direct_entry_order)}
        for cid, comp in enumerate(sccs):
            if comp_indeg[cid] != 0:
                continue
            direct_candidates = [sid for sid in comp if sid in direct_entry_paths_by_entry]
            target_sid = (
                min(direct_candidates, key=lambda s: direct_rank_map[s])
                if direct_candidates
                else min(comp, key=lambda s: app_rank_map[s])
            )
            pair = (effective_root, target_sid)
            if pair not in topo_map:
                topo_map[pair] = {
                    "from": effective_root,
                    "to": target_sid,
                    "edge_kind": "direct_entry",
                    "path_ids": list(direct_entry_paths_by_entry.get(target_sid) or []),
                    "actions": ["Direct entry (skipped launch flow)"],
                }
                direct_order.append(pair)

    all_edge_pairs = topo_order + direct_order
    raw_adj: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    raw_indeg: dict[str, int] = {sid: 0 for sid in appearance_order}
    for u, v in all_edge_pairs:
        raw_adj[u].append(v)
        raw_indeg[v] += 1

    dfs_seeds: list[str] = [effective_root]
    for sid in appearance_order:
        if raw_indeg[sid] == 0 and sid not in dfs_seeds:
            dfs_seeds.append(sid)
    for p in paths:
        e = str(p.get("entry_screen") or "")
        if e and e in screen_meta and e not in dfs_seeds:
            dfs_seeds.append(e)
    for sid in appearance_order:
        if sid not in dfs_seeds:
            dfs_seeds.append(sid)

    color: dict[str, int] = {sid: 0 for sid in appearance_order}
    reversed_pairs: set[tuple[str, str]] = set()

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
        u, v = pair
        is_rev = pair in reversed_pairs
        du, dv = (v, u) if is_rev else (u, v)
        if du == dv:
            continue
        dag_edges.append((du, dv, pair, is_rev))
        if dv not in dag_succs[du]:
            dag_succs[du].append(dv)
            dag_preds[dv].append(du)

    indeg = {sid: len(dag_preds[sid]) for sid in appearance_order}
    topo_seq: list[str] = []
    zero_q = [sid for sid in dfs_seeds if indeg[sid] == 0]
    while zero_q:
        u = zero_q.pop(0)
        topo_seq.append(u)
        for v in dag_succs[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                zero_q.append(v)

    layer_of = {sid: 0 for sid in appearance_order}
    for u in topo_seq:
        for v in dag_succs[u]:
            if layer_of[v] < layer_of[u] + 1:
                layer_of[v] = layer_of[u] + 1

    for u in reversed(topo_seq):
        if u != effective_root and not dag_preds[u] and dag_succs[u]:
            target_l = min(layer_of[c] for c in dag_succs[u]) - 1
            if target_l > layer_of[u]:
                layer_of[u] = target_l

    min_layer = min(layer_of.values())
    if min_layer != 0:
        for sid in layer_of:
            layer_of[sid] -= min_layer
    max_layer = max(layer_of.values())

    app_rank = {sid: idx for idx, sid in enumerate(appearance_order)}
    layer_items: dict[int, list[str]] = {l: [] for l in range(max_layer + 1)}
    for sid in sorted(appearance_order, key=lambda s: app_rank[s]):
        layer_items[layer_of[sid]].append(sid)

    is_virtual: set[str] = set()
    edge_chains: list[dict[str, Any]] = []
    seg_next: dict[str, list[str]] = {sid: [] for sid in appearance_order}
    seg_prev: dict[str, list[str]] = {sid: [] for sid in appearance_order}

    for e_idx, (du, dv, orig_pair, is_rev) in enumerate(dag_edges):
        lu, lv = layer_of[du], layer_of[dv]
        if lv <= lu:
            raise AssertionError(f"DAG edge {du} -> {dv} violated topological layer order ({lu} -> {lv})")
        chain: list[str] = [du]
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
        for l in range(1, max_layer + 1):
            prev_pos = {nid: idx for idx, nid in enumerate(layer_items[l - 1])}
            cur_pos = {nid: idx for idx, nid in enumerate(layer_items[l])}
            layer_items[l].sort(
                key=lambda nid: (
                    (sum(preds) / len(preds))
                    if (preds := [prev_pos[p] for p in seg_prev.get(nid, []) if p in prev_pos])
                    else float(cur_pos[nid]),
                    1 if nid in is_virtual else 0,
                    cur_pos[nid],
                )
            )
        for l in range(max_layer - 1, -1, -1):
            next_pos = {nid: idx for idx, nid in enumerate(layer_items[l + 1])}
            cur_pos = {nid: idx for idx, nid in enumerate(layer_items[l])}
            layer_items[l].sort(
                key=lambda nid: (
                    (sum(succs) / len(succs))
                    if (succs := [next_pos[s] for s in seg_next.get(nid, []) if s in next_pos])
                    else float(cur_pos[nid]),
                    1 if nid in is_virtual else 0,
                    cur_pos[nid],
                )
            )

    max_slots = max(len(items) for items in layer_items.values())
    canvas_w = max(560, (max_layer + 1) * node_w + max(0, max_layer) * col_gap + 2 * pad_x)
    canvas_h = max(240, max_slots * row_step - row_gap + 2 * pad_y)

    coords: dict[str, tuple[float, float]] = {}
    for l in range(max_layer + 1):
        items = layer_items[l]
        total_h = len(items) * row_step - (row_gap if items else 0)
        start_y = max(float(pad_y), (canvas_h - total_h) / 2.0)
        x = float(pad_x + l * col_step)
        for idx, nid in enumerate(items):
            coords[nid] = (x, start_y + idx * row_step)

    for l in range(1, max_layer + 1):
        items = layer_items[l]
        if not items:
            continue
        x = coords[items[0]][0]
        desired = [
            coords[preds[0]][1]
            if len(preds := seg_prev.get(nid, [])) == 1 and len(seg_next.get(preds[0], [])) == 1
            else coords[nid][1]
            for nid in items
        ]
        for i in range(1, len(desired)):
            if desired[i] < desired[i - 1] + row_step:
                desired[i] = desired[i - 1] + row_step
        max_allowed = canvas_h - pad_y - node_h
        if desired[-1] > max_allowed:
            shift = desired[-1] - max_allowed
            desired = [y - shift for y in desired]
            for i in range(len(desired) - 2, -1, -1):
                if desired[i] > desired[i + 1] - row_step:
                    desired[i] = desired[i + 1] - row_step
        for idx, nid in enumerate(items):
            y_val = max(float(pad_y), desired[idx])
            if idx > 0 and y_val < coords[items[idx - 1]][1] + row_step:
                y_val = coords[items[idx - 1]][1] + row_step
            coords[nid] = (x, y_val)

    max_y_bottom = max(coords[nid][1] + node_h for nid in coords) + pad_y
    if max_y_bottom > canvas_h:
        canvas_h = int(round(max_y_bottom))

    def _ranked_path_ids_for_screen(sid: str) -> list[str]:
        candidates: list[tuple[tuple[int, int, int, int, int], str]] = []
        for p_idx, p in enumerate(paths):
            pid = str(p.get("path_id") or "")
            if not pid:
                continue
            p_entry, p_focus = str(p.get("entry_screen") or ""), str(p.get("focus_screen") or "")
            p_steps = list(p.get("steps") or [])
            touches_step = any(
                str(st.get("from_screen") or "") == sid or str(st.get("to_screen") or "") == sid for st in p_steps
            )
            defect_on_sid = any(
                (str(d.get("scene_screen") or "").strip() or (p_focus if p_focus else p_entry)) == sid
                for d in (p.get("defects") or [])
            )
            if not (p_entry == sid or p_focus == sid or touches_step or defect_on_sid):
                continue
            last_to = str(p_steps[-1].get("to_screen") or "") if p_steps else ""
            candidates.append(
                (
                    (
                        0 if defect_on_sid else 1,
                        0 if p_focus == sid else 1,
                        0 if last_to == sid else 1,
                        0 if p_entry == sid else 1,
                        p_idx,
                    ),
                    pid,
                )
            )
        candidates.sort(key=lambda item: item[0])
        return [pid for _, pid in candidates]

    nodes_out: list[dict[str, Any]] = []
    for l in range(max_layer + 1):
        for nid in layer_items[l]:
            if nid not in is_virtual:
                x, y = coords[nid]
                nodes_out.append(
                    {
                        "screen_id": nid,
                        "title": str(screen_meta[nid].get("title") or nid),
                        "layer": l,
                        "x": round(x, 1),
                        "y": round(y, 1),
                        "w": node_w,
                        "h": node_h,
                        "is_root": nid == effective_root,
                        "defect_count": defect_counts.get(nid, 0),
                        "path_ids": _ranked_path_ids_for_screen(nid),
                    }
                )

    edges_out: list[dict[str, Any]] = []
    for item in edge_chains:
        orig_u, orig_v = item["orig"]
        info = topo_map[(orig_u, orig_v)]
        is_rev = bool(item["reversed"])
        chain = list(reversed(item["chain"])) if is_rev else item["chain"]
        if is_rev:
            ux, uy = coords[orig_u]
            vx, vy = coords[orig_v]
            y_arch = max(18.0, min(uy, vy) - 34.0)
            pts = [
                [round(ux + node_w * 0.5, 1), round(uy, 1)],
                [round(ux + node_w * 0.5, 1), round(y_arch, 1)],
                [round(vx + node_w * 0.5, 1), round(y_arch, 1)],
                [round(vx + node_w * 0.5, 1), round(vy, 1)],
            ]
        else:
            pts = [
                [
                    round(coords[nid][0] + (node_w if idx == 0 else (0 if idx == len(chain) - 1 else node_w * 0.5)), 1),
                    round(coords[nid][1] + node_h * 0.5, 1),
                ]
                for idx, nid in enumerate(chain)
            ]
        edges_out.append(
            {
                "from": orig_u,
                "to": orig_v,
                "edge_kind": str(info.get("edge_kind") or "transition"),
                "path_ids": list(info["path_ids"]),
                "action": info["actions"][0] if info["actions"] else "navigate",
                "reversed": is_rev,
                "points": pts,
            }
        )

    for u in appearance_order:
        if u in self_loop_map:
            loop = self_loop_map[u]
            ux, uy = coords[u]
            edges_out.append(
                {
                    "from": u,
                    "to": u,
                    "edge_kind": "self_loop",
                    "path_ids": list(loop["path_ids"]),
                    "action": loop["actions"][0] if loop["actions"] else "inspect",
                    "reversed": True,
                    "points": [
                        [round(ux + node_w * 0.72, 1), round(uy, 1)],
                        [round(ux + node_w * 0.85, 1), round(max(12.0, uy - 26.0), 1)],
                        [round(ux + node_w * 0.28, 1), round(max(12.0, uy - 26.0), 1)],
                        [round(ux + node_w * 0.28, 1), round(uy, 1)],
                    ],
                }
            )

    return {"nodes": nodes_out, "edges": edges_out, "width": int(round(canvas_w)), "height": int(round(canvas_h))}


# --- report/media_packager.py ---

def find_repo_root(session_dir: str) -> str:
    """Locate repository root above `.auto-refine/` if present."""
    cur = os.path.abspath(session_dir)
    for _ in range(8):
        if os.path.basename(cur) == ".auto-refine":
            return os.path.dirname(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.abspath(session_dir)


def resolve_media_path(raw_path: str | None, session_dir: str, repo_root: str) -> str | None:
    """Resolve a media path against absolute, session_dir, or repo_root."""
    if not raw_path or not str(raw_path).strip():
        return None
    cand = str(raw_path).strip()
    if os.path.isabs(cand):
        return cand if os.path.isfile(cand) else None
    for base in (session_dir, repo_root, os.getcwd()):
        joined = os.path.abspath(os.path.join(base, cand))
        if os.path.isfile(joined):
            return joined
    return None


def copy_image_asset(src_path: str | None, dst_dir: str, stem: str) -> str | None:
    """Copy an image file into `dst_dir/<stem><ext>` and return destination path."""
    if not src_path or not os.path.isfile(src_path):
        return None
    os.makedirs(dst_dir, exist_ok=True)
    _, ext = os.path.splitext(src_path)
    ext = ext.lower() if ext else ".png"
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = ".png"
    dst_path = os.path.join(dst_dir, f"{stem}{ext}")
    if os.path.abspath(src_path) != os.path.abspath(dst_path):
        shutil.copy2(src_path, dst_path)
    return dst_path


def probe_video_stream(video_path: str) -> dict[str, Any]:
    """Read width, height, and duration of primary video stream via ffprobe."""
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height,duration",
            "-show_entries",
            "format=duration",
            "-of",
            "json",
            video_path,
        ],
        text=True,
    )
    payload = json.loads(out)
    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    if not streams:
        return {"width": 0, "height": 0, "duration": 0.0}
    s0 = streams[0]
    dur_raw = s0.get("duration") or fmt.get("duration") or 0.0
    return {"width": int(s0.get("width") or 0), "height": int(s0.get("height") or 0), "duration": float(dur_raw)}


def trim_or_transcode_clip(
    src_video: str,
    dst_video: str,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> str:
    """Trim and normalize a clip to browser-compatible H.264 MP4 with even dimensions."""
    os.makedirs(os.path.dirname(dst_video), exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start_sec is not None and start_sec > 0.0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    cmd.extend(["-i", src_video])
    if end_sec is not None and end_sec > 0.0:
        if start_sec is not None and end_sec > start_sec:
            cmd.extend(["-t", f"{end_sec - start_sec:.3f}"])
        elif start_sec is None or start_sec <= 0.0:
            cmd.extend(["-t", f"{end_sec:.3f}"])
    cmd.extend(
        [
            "-an",
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            dst_video,
        ]
    )
    subprocess.check_call(cmd)
    return dst_video


def stitch_side_by_side(before_mp4: str, after_mp4: str, compare_mp4: str, gap_px: int = 8) -> str:
    """Create a synchronized side-by-side comparison MP4 using scale + pad + hstack."""
    info_b = probe_video_stream(before_mp4)
    info_a = probe_video_stream(after_mp4)
    target_h = min(720, max(info_b["height"], info_a["height"], 2))
    target_h = max(2, target_h - (target_h % 2))

    dur_b = max(0.0, float(info_b["duration"]))
    dur_a = max(0.0, float(info_a["duration"]))

    left_chain = f"[0:v]fps=30,scale=-2:{target_h}"
    right_chain = f"[1:v]fps=30,scale=-2:{target_h}"
    if dur_b > 0.0 and dur_a > 0.0 and abs(dur_b - dur_a) > 0.02:
        if dur_b < dur_a:
            left_chain += f",tpad=stop_mode=clone:stop_duration={(dur_a - dur_b) + 0.25:.3f}"
        else:
            right_chain += f",tpad=stop_mode=clone:stop_duration={(dur_b - dur_a) + 0.25:.3f}"

    left_chain += f",pad=iw+{gap_px}:ih:0:0:color=#27272a[left]"
    right_chain += "[right]"
    filter_complex = f"{left_chain};{right_chain};[left][right]hstack=inputs=2:shortest=1[outv]"

    os.makedirs(os.path.dirname(compare_mp4), exist_ok=True)
    subprocess.check_call(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            before_mp4,
            "-i",
            after_mp4,
            "-filter_complex",
            filter_complex,
            "-map",
            "[outv]",
            "-an",
            "-r",
            "30",
            "-video_track_timescale",
            "30000",
            "-c:v",
            "libx264",
            "-profile:v",
            "high",
            "-level:v",
            "4.2",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            compare_mp4,
        ]
    )
    return compare_mp4


def compute_stitched_video_layout(before_mp4: str, after_mp4: str, gap_px: int = 8) -> dict[str, float] | None:
    """Compute exact normalized [0..1] Before/After pane offsets and widths for `compare.mp4`."""
    try:
        info_b = probe_video_stream(before_mp4)
        info_a = probe_video_stream(after_mp4)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    bw, bh = int(info_b.get("width") or 0), int(info_b.get("height") or 0)
    aw, ah = int(info_a.get("width") or 0), int(info_a.get("height") or 0)
    if bw <= 0 or bh <= 0 or aw <= 0 or ah <= 0:
        return None
    target_h = max(2, min(720, max(bh, ah, 2)) & ~1)
    left_w = max(2, int(round((target_h * bw / bh) / 2.0)) * 2)
    right_w = max(2, int(round((target_h * aw / ah) / 2.0)) * 2)
    total_w = float(left_w + gap_px + right_w)
    if total_w <= 0:
        return None
    return {
        "before_x": 0.0,
        "before_w": round(left_w / total_w, 5),
        "after_x": round((left_w + gap_px) / total_w, 5),
        "after_w": round(right_w / total_w, 5),
    }


def safe_video_dimensions(video_path: str | None) -> list[int] | None:
    if not video_path or not os.path.isfile(video_path) or not shutil.which("ffprobe"):
        return None
    try:
        info = probe_video_stream(video_path)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    return [w, h] if (w > 0 and h > 0) else None


def package_snapshot_media(
    snapshot: dict[str, Any] | None,
    dst_dir: str,
    stem: str,
    session_dir: str,
    repo_root: str,
    out_dir: str,
    stitch_videos: bool,
) -> dict[str, Any] | None:
    if not snapshot:
        return None
    frame_src = resolve_media_path(snapshot.get("overview_frame"), session_dir, repo_root)
    frame_dst = copy_image_asset(frame_src, dst_dir, stem)
    video_src = resolve_media_path(snapshot.get("video"), session_dir, repo_root)
    video_dst: str | None = None
    if video_src:
        os.makedirs(dst_dir, exist_ok=True)
        cand = os.path.join(dst_dir, f"{stem}.mp4")
        if stitch_videos and shutil.which("ffmpeg"):
            trim_or_transcode_clip(video_src, cand)
        else:
            shutil.copy2(video_src, cand)
        video_dst = cand
    frame_dim = probe_image_dimensions(frame_dst) if frame_dst else None
    return {
        "frame_rel": os.path.relpath(frame_dst, out_dir).replace(os.sep, "/") if frame_dst else None,
        "frame_size": [frame_dim[0], frame_dim[1]] if frame_dim else None,
        "video_rel": os.path.relpath(video_dst, out_dir).replace(os.sep, "/") if video_dst else None,
        "video_size": safe_video_dimensions(video_dst),
        "note": str(snapshot.get("note") or ""),
        "case_id": str(snapshot.get("case_id") or ""),
        "run_dir": str(snapshot.get("run_dir") or ""),
        "recorded_at": str(snapshot.get("recorded_at") or ""),
    }


def _decode_rgb_grid(img_path: str, w: int, h: int) -> bytes | None:
    expected_bytes = w * h * 3
    try:
        raw = subprocess.check_output(
            ["ffmpeg", "-v", "error", "-i", img_path, "-vf", f"scale={w}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
        )
        return raw if len(raw) >= expected_bytes else None
    except (OSError, subprocess.SubprocessError):
        return None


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

    dim_b = probe_image_dimensions(before_path)
    dim_a = probe_image_dimensions(after_path)
    if not dim_b or not dim_a:
        return True
    ar_b = dim_b[0] / max(1, dim_b[1])
    ar_a = dim_a[0] / max(1, dim_a[1])
    if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
        return True
    if not shutil.which("ffmpeg"):
        return True

    w = 120
    h = max(32, min(160, int(round(120 * dim_b[1] / max(1, dim_b[0])))))
    rgb_b = _decode_rgb_grid(before_path, w, h)
    rgb_a = _decode_rgb_grid(after_path, w, h)
    if not rgb_b or not rgb_a:
        return True

    status_rows = max(1, int(h * 0.04))
    status_changed = 0
    body_changed = 0
    for y in range(h):
        row_off = y * w * 3
        for x in range(w):
            idx = row_off + x * 3
            diff = abs(rgb_b[idx] - rgb_a[idx]) + abs(rgb_b[idx + 1] - rgb_a[idx + 1]) + abs(rgb_b[idx + 2] - rgb_a[idx + 2])
            if diff > 36:
                if y < status_rows:
                    status_changed += 1
                else:
                    body_changed += 1
    return False if body_changed == 0 else (((body_changed + status_changed) / float(w * h)) >= 0.005)


def detect_diff_annotations(before_path: str, after_path: str) -> list[dict[str, Any]]:
    """Detect localized pixel-diff bounding boxes between matching Before/After images."""
    if not before_path or not after_path or not shutil.which("ffmpeg"):
        return []
    if not (os.path.isfile(before_path) and os.path.isfile(after_path)):
        return []
    dim_b = probe_image_dimensions(before_path)
    dim_a = probe_image_dimensions(after_path)
    if not dim_b or not dim_a:
        return []
    ar_b = dim_b[0] / max(1, dim_b[1])
    ar_a = dim_a[0] / max(1, dim_a[1])
    if abs(ar_b - ar_a) / max(ar_b, 1e-6) > 0.05:
        return []

    w = 120
    h = max(32, min(160, int(round(120 * dim_b[1] / max(1, dim_b[0])))))
    rgb_b = _decode_rgb_grid(before_path, w, h)
    rgb_a = _decode_rgb_grid(after_path, w, h)
    if not rgb_b or not rgb_a:
        return []

    grid = [[0] * w for _ in range(h)]
    for y in range(h):
        row_off = y * w * 3
        for x in range(w):
            idx = row_off + x * 3
            if abs(rgb_b[idx] - rgb_a[idx]) + abs(rgb_b[idx + 1] - rgb_a[idx + 1]) + abs(rgb_b[idx + 2] - rgb_a[idx + 2]) > 48:
                grid[y][x] = 1

    vis = [[False] * w for _ in range(h)]
    candidates: list[tuple[int, float, float, float, float]] = []
    total_cells = float(w * h)
    for y in range(h):
        for x in range(w):
            if not grid[y][x] or vis[y][x]:
                continue
            stack = [(x, y)]
            vis[y][x] = True
            x0 = x1 = x
            y0 = y1 = y
            cnt = 0
            while stack:
                cx, cy = stack.pop()
                cnt += 1
                x0, x1 = min(x0, cx), max(x1, cx)
                y0, y1 = min(y0, cy), max(y1, cy)
                for dy in range(-3, 4):
                    ny = cy + dy
                    if 0 <= ny < h:
                        row = grid[ny]
                        vrow = vis[ny]
                        for dx in range(-3, 4):
                            nx = cx + dx
                            if 0 <= nx < w and row[nx] and not vrow[nx]:
                                vrow[nx] = True
                                stack.append((nx, ny))
            if cnt < 8 or (((x1 - x0 + 1) * (y1 - y0 + 1)) / total_cells) > 0.65:
                continue
            pad = 0.015
            nx0, ny0 = max(0.0, (x0 / float(w)) - pad), max(0.0, (y0 / float(h)) - pad)
            nx1, ny1 = min(1.0, ((x1 + 1) / float(w)) + pad), min(1.0, ((y1 + 1) / float(h)) + pad)
            candidates.append((cnt, nx0, ny0, max(0.01, nx1 - nx0), max(0.01, ny1 - ny0)))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [
        {
            "x": round(nx, 4),
            "y": round(ny, 4),
            "w": round(nw, 4),
            "h": round(nh, 4),
            "label": f"Pixel diff #{idx}",
            "side": "both",
            "source": "diff",
            "auto_detected": True,
        }
        for idx, (_cnt, nx, ny, nw, nh) in enumerate(candidates[:3], start=1)
    ]


def package_defect_media(
    defect: dict[str, Any],
    path_id: str,
    session_dir: str,
    repo_root: str,
    out_dir: str,
    stitch_videos: bool,
) -> dict[str, Any]:
    defect_id = str(defect["defect_id"])
    dst_dir = os.path.join(out_dir, "media", path_id, defect_id)

    before_obj = defect.get("before") or {}
    after_obj = defect.get("after") or {}

    b_frame_dst = copy_image_asset(resolve_media_path(before_obj.get("frame"), session_dir, repo_root), dst_dir, "before")
    a_frame_dst = copy_image_asset(resolve_media_path(after_obj.get("frame"), session_dir, repo_root), dst_dir, "after")
    b_vid_src = resolve_media_path(before_obj.get("video"), session_dir, repo_root)
    a_vid_src = resolve_media_path(after_obj.get("video"), session_dir, repo_root)

    b_vid_dst: str | None = None
    a_vid_dst: str | None = None
    cmp_vid_dst: str | None = None
    cmp_vid_layout: dict[str, float] | None = None

    has_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    if stitch_videos and has_ffmpeg and defect.get("category") == "motion":
        if b_vid_src:
            b_vid_dst = trim_or_transcode_clip(
                b_vid_src, os.path.join(dst_dir, "before.mp4"), before_obj.get("clip_start_sec"), before_obj.get("clip_end_sec")
            )
        if a_vid_src:
            a_vid_dst = trim_or_transcode_clip(
                a_vid_src, os.path.join(dst_dir, "after.mp4"), after_obj.get("clip_start_sec"), after_obj.get("clip_end_sec")
            )
        if b_vid_dst and a_vid_dst:
            cmp_vid_dst = stitch_side_by_side(b_vid_dst, a_vid_dst, os.path.join(dst_dir, "compare.mp4"))
            cmp_vid_layout = compute_stitched_video_layout(b_vid_dst, a_vid_dst)
    else:
        if b_vid_src:
            os.makedirs(dst_dir, exist_ok=True)
            b_vid_dst = os.path.join(dst_dir, "before.mp4")
            shutil.copy2(b_vid_src, b_vid_dst)
        if a_vid_src:
            os.makedirs(dst_dir, exist_ok=True)
            a_vid_dst = os.path.join(dst_dir, "after.mp4")
            shutil.copy2(a_vid_src, a_vid_dst)

    def _rel(p: str | None) -> str | None:
        return os.path.relpath(p, out_dir).replace(os.sep, "/") if p else None

    raw_annotations = defect.get("annotations")
    audit_annotations = (
        [{**ann, "source": "audit", "auto_detected": False} for ann in normalize_annotations(raw_annotations)]
        if isinstance(raw_annotations, list) and raw_annotations
        else []
    )
    diff_annotations = detect_diff_annotations(b_frame_dst, a_frame_dst) if (b_frame_dst and a_frame_dst) else []

    b_frame_dim = probe_image_dimensions(b_frame_dst) if b_frame_dst else None
    a_frame_dim = probe_image_dimensions(a_frame_dst) if a_frame_dst else None
    return {
        "defect_id": defect_id,
        "path_id": path_id,
        "scene_screen": str(defect.get("scene_screen") or ""),
        "step_index": defect.get("step_index"),
        "title": str(defect.get("title") or defect_id),
        "category": str(defect.get("category") or "static"),
        "severity": str(defect.get("severity") or "medium"),
        "status": str(defect.get("status") or "open"),
        "what_changed": list(defect.get("what_changed") or []),
        "fix_summary": str(defect.get("fix_summary") or ""),
        "changed_files": list(defect.get("changed_files") or []),
        "annotations": audit_annotations + diff_annotations,
        "before": {
            "frame_rel": _rel(b_frame_dst),
            "frame_size": [b_frame_dim[0], b_frame_dim[1]] if b_frame_dim else None,
            "video_rel": _rel(b_vid_dst),
            "video_size": safe_video_dimensions(b_vid_dst),
            "note": str(before_obj.get("note") or ""),
            "run_dir": str(before_obj.get("run_dir") or ""),
        },
        "after": {
            "frame_rel": _rel(a_frame_dst),
            "frame_size": [a_frame_dim[0], a_frame_dim[1]] if a_frame_dim else None,
            "video_rel": _rel(a_vid_dst),
            "video_size": safe_video_dimensions(a_vid_dst),
            "note": str(after_obj.get("note") or ""),
            "run_dir": str(after_obj.get("run_dir") or ""),
        },
        "compare_video_rel": _rel(cmp_vid_dst),
        "compare_video_size": safe_video_dimensions(cmp_vid_dst),
        "compare_video_layout": cmp_vid_layout,
        "round_id": str(defect.get("round_id") or "").strip() or None,
        "wave": defect.get("wave") if isinstance(defect.get("wave"), int) else None,
    }


# --- report/builder.py ---

def render_summary_markdown(model: dict[str, Any]) -> str:
    lines: list[str] = []
    app_name = sanitize_display_label(model.get("app_name") or "Application", "Application")
    platform = model.get("platform") or ""
    session_id = model.get("session_id") or ""
    stats = model["stats"]

    lines.append(f"# {app_name} — Before / After Comparison Summary")
    lines.append("")
    lines.append(f"- **Session:** `{session_id}`")
    if platform:
        lines.append(f"- **Platform:** {platform}")
    if model.get("root_screen"):
        lines.append(f"- **Root Screen:** `{model['root_screen']}`")
    lines.append("- **Interactive Offline Report:** [index.html](index.html)")
    lines.append(
        f"- **Exploration Path Coverage:** {stats['paths_passed']} / {stats['paths_total']} passed "
        f"({stats['screens_total']} screens mapped)"
    )
    lines.append(
        f"- **Resolved Issues:** {stats['defects_fixed']} / {stats['defects_total']} fixed "
        f"({stats['defects_static']} static, {stats['defects_motion']} motion)"
    )
    if stats.get("rounds_total", 0) > 0:
        lines.append(f"- **Refinement Rounds:** {stats['rounds_total']} total ({stats.get('rounds_refined', 0)} refined)")
    lines.append("")

    if model.get("rounds"):
        lines.append("## Refinement Rounds")
        lines.append("")
        lines.append("| Round | Wave | Path(s) | Status | Fixed Issues |")
        lines.append("| --- | --- | --- | --- | --- |")
        path_titles = {p["path_id"]: p["title"] for p in model["paths"]}
        for r in model["rounds"]:
            if r.get("wave") and r.get("commit"):
                wave_cell = f"Wave {r['wave']} (`{r['commit']}`)"
            elif r.get("wave"):
                wave_cell = f"Wave {r['wave']}"
            else:
                wave_cell = "—"
            p_labels = [
                f"{escape_markdown_cell(path_titles.get(pid, pid))} (`{escape_markdown_cell(pid)}`)"
                for pid in (r.get("path_ids") or [])
            ]
            path_cell = ", ".join(p_labels) if p_labels else "—"
            fix_cell = f"{r['defects_fixed']}/{r['defects_total']}" if r["defects_total"] > 0 else "Clean pass"
            lines.append(
                f"| {escape_markdown_cell(r['label'])} (`{escape_markdown_cell(r['round_id'])}`) | "
                f"{wave_cell} | {path_cell} | {escape_markdown_cell(r['status'])} | {fix_cell} |"
            )
        lines.append("")

    src_md = render_markdown_sections(model)
    if src_md:
        lines.append(src_md.strip())
        lines.append("")

    lines.append("## Exploration Path Coverage")
    lines.append("")
    lines.append("| Path | Priority | Status | Fixed Issues | Entrance Overview |")
    lines.append("| --- | --- | --- | --- | --- |")
    src_ctx = model.get("source_context")
    src_ent_lbl = sanitize_display_label((src_ctx or {}).get("source_label"), "Source") if isinstance(src_ctx, dict) else "Source"
    for p in model["paths"]:
        fixed_cnt = sum(1 for d in p["defects"] if d["status"] == "fixed")
        total_cnt = len(p["defects"])
        src_rel = (p.get("source_reference") or {}).get("frame_rel") if isinstance(p.get("source_reference"), dict) else None
        base_rel = p["baseline"].get("frame_rel") if p.get("baseline") else None
        fin_rel = p["final"].get("frame_rel") if p.get("final") else None
        ent_parts: list[str] = []
        if src_rel:
            ent_parts.append(f"[{escape_markdown_cell(src_ent_lbl)}]({src_rel})")
        if p.get("entrance_changed") and base_rel and fin_rel:
            ent_parts.append(f"[Before]({base_rel}) / [After]({fin_rel})")
        elif fin_rel or base_rel:
            ent_parts.append(f"[Scene]({fin_rel or base_rel})")
        entrance_cell = " · ".join(ent_parts) if ent_parts else "—"
        lines.append(
            f"| {escape_markdown_cell(p['title'])} (`{escape_markdown_cell(p['path_id'])}`) | "
            f"{escape_markdown_cell(p['priority'])} | {escape_markdown_cell(p['status'])} | "
            f"{fixed_cnt}/{total_cnt} | {entrance_cell} |"
        )

    lines.append("")
    lines.append("## All Fixed & Tracked Issues")
    lines.append("")
    all_defects = [{**d, "path_title": p["title"]} for p in model["paths"] for d in p["defects"]]
    if not all_defects:
        lines.append("No visual or motion defects were recorded in this session.")
    else:
        for d in all_defects:
            cat_label = "Motion & Transition" if d["category"] == "motion" else "Static Layout"
            lines.append(f"### [{d['status'].upper()}] {d['title']} (`{d['defect_id']}`)")
            lines.append("")
            lines.append(f"- **Exploration Path:** {d['path_title']} (`{d['path_id']}`)")
            if d["scene_screen"]:
                lines.append(f"- **Scene:** `{d['scene_screen']}`")
            lines.append(f"- **Category / Severity:** {cat_label} / {d['severity']}")
            if d.get("what_changed"):
                lines.append("- **What Changed:**")
                for bullet in d["what_changed"]:
                    lines.append(f"  - {bullet}")
            else:
                if d["before"]["note"]:
                    lines.append(f"- **Before:** {d['before']['note']}")
                if d["after"]["note"]:
                    lines.append(f"- **After:** {d['after']['note']}")
            if d["fix_summary"]:
                lines.append(f"- **Technical Change:** {d['fix_summary']}")
            if d["changed_files"]:
                lines.append(f"- **Changed Files:** {', '.join(f'`{f}`' for f in d['changed_files'])}")
            lines.append("")
            if d["compare_video_rel"]:
                lines.append(f"- **Side-by-Side Motion Clip:** [compare.mp4]({d['compare_video_rel']})")
            elif d["before"]["video_rel"] or d["after"]["video_rel"]:
                vparts = []
                if d["before"]["video_rel"]:
                    vparts.append(f"[Before Clip]({d['before']['video_rel']})")
                if d["after"]["video_rel"]:
                    vparts.append(f"[After Clip]({d['after']['video_rel']})")
                lines.append(f"- **Motion Clips:** {' | '.join(vparts)}")

            if d["before"]["frame_rel"] or d["after"]["frame_rel"]:
                three_way = render_defect_three_way_table(d, src_ctx["source_label"]) if isinstance(src_ctx, dict) else None
                if three_way:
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
        model = {
            **model,
            "graph_layout": compute_layered_graph_layout(
                list(model.get("screens") or []),
                list(model.get("paths") or []),
                root_screen=str(model.get("root_screen") or "") or None,
            ),
        }
    app_title = sanitize_display_label(model.get("app_name") or "Auto Refine", "Auto Refine")
    title_escaped = html.escape(f"{app_title} — Before / After Comparison Report")
    payload_json = json.dumps(model, ensure_ascii=False).replace("</", "<\\/")

    with open(os.path.join(TEMPLATES_DIR, "report.html"), "r", encoding="utf-8") as fh:
        tpl_html = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "report.css"), "r", encoding="utf-8") as fh:
        tpl_css = fh.read()
    with open(os.path.join(TEMPLATES_DIR, "report.js"), "r", encoding="utf-8") as fh:
        tpl_js = fh.read()

    rendered = (
        tpl_html.replace("{{TITLE_ESCAPED}}", title_escaped, 1)
        .replace("/*__REPORT_CSS__*/", tpl_css, 1)
        .replace("/*__REPORT_JS__*/", tpl_js, 1)
        .replace("{{PAYLOAD_JSON}}", payload_json, 1)
    )
    return rendered


def write_latest_pointer(pointer_path: str, index_html_path: str) -> str:
    """Write a 100% offline relative HTML redirect at `.auto-refine/latest-report.html`."""
    pointer_abs = os.path.abspath(pointer_path)
    os.makedirs(os.path.dirname(pointer_abs), exist_ok=True)
    rel_target = os.path.relpath(os.path.abspath(index_html_path), os.path.dirname(pointer_abs)).replace(os.sep, "/")
    escaped = html.escape(rel_target)
    content = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="UTF-8" />\n'
        f'<meta http-equiv="refresh" content="0; url={escaped}" />\n'
        "<title>Latest Auto-Refine Comparison Report</title>\n"
        "</head>\n"
        "<body>\n"
        f'<p>Redirecting to <a href="{escaped}">{escaped}</a>...</p>\n'
        f"<script>window.location.replace({json.dumps(rel_target)});</script>\n"
        "</body>\n"
        "</html>\n"
    )
    tmp_path = f"{pointer_abs}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.replace(tmp_path, pointer_abs)
    return pointer_abs


def build_report(
    session_dir: str,
    map_path: str | None = None,
    out_dir: str | None = None,
    latest_pointer: str | None = None,
    stitch_videos: bool = True,
    include_raw_instructions: bool = False,
) -> dict[str, Any]:
    """Build self-contained offline Before/After comparison report for `session_dir`."""
    session_abs = os.path.abspath(session_dir)
    resolved_map = os.path.abspath(map_path) if map_path else os.path.join(session_abs, "exploration_map.json")
    if not os.path.isfile(resolved_map):
        raise FileNotFoundError(f"Missing exploration_map.json: {resolved_map}")

    resolved_out = os.path.abspath(out_dir) if out_dir else os.path.join(session_abs, "report")
    os.makedirs(os.path.join(resolved_out, "media"), exist_ok=True)

    raw_map = load_map(resolved_map)
    diag = validate_map(resolved_map)
    if not diag["valid"]:
        raise ValueError("Invalid exploration_map.json (single-root validation failed): " + "; ".join(diag["errors"]))
    projected = project_v2_session_for_report(session_abs, raw_map)
    root_screen = str(projected["root_screen"] or "")
    repo_root = find_repo_root(session_abs)

    packaged_paths: list[dict[str, Any]] = []
    total_defects = fixed_defects = static_defects = motion_defects = passed_paths = 0

    for p in projected.get("paths", []):
        pid = str(p["path_id"])
        path_media_dir = os.path.join(resolved_out, "media", pid)
        base_pkg = package_snapshot_media(
            p.get("baseline"), path_media_dir, "baseline", session_abs, repo_root, resolved_out, stitch_videos
        )
        fin_pkg = package_snapshot_media(
            p.get("final"), path_media_dir, "final", session_abs, repo_root, resolved_out, stitch_videos
        )
        if p.get("status") == "passed":
            passed_paths += 1

        pkg_defects: list[dict[str, Any]] = []
        for d in p.get("defects", []):
            d_pkg = package_defect_media(d, pid, session_abs, repo_root, resolved_out, stitch_videos)
            pkg_defects.append(d_pkg)
            total_defects += 1
            if d_pkg["status"] == "fixed":
                fixed_defects += 1
            if d_pkg["category"] == "motion":
                motion_defects += 1
            else:
                static_defects += 1

        base_file = os.path.join(resolved_out, base_pkg["frame_rel"]) if (base_pkg and base_pkg.get("frame_rel")) else None
        fin_file = os.path.join(resolved_out, fin_pkg["frame_rel"]) if (fin_pkg and fin_pkg.get("frame_rel")) else None
        entrance_changed = frames_visually_differ(base_file, fin_file)
        entrance_annotations = detect_diff_annotations(base_file, fin_file) if (entrance_changed and base_file and fin_file) else []

        packaged_paths.append(
            {
                "path_id": pid,
                "title": str(p.get("title") or pid),
                "priority": str(p.get("priority") or "P1"),
                "status": str(p.get("status") or "pending"),
                "entry_screen": str(p.get("entry_screen") or ""),
                "focus_screen": str(p.get("focus_screen") or ""),
                "direct_entry": bool(p.get("direct_entry", False)),
                "conditions": dict(p.get("conditions") or {}),
                "tags": list(p.get("tags") or []),
                "discovery_source": str(p.get("discovery_source") or "accessibility_tree"),
                "steps": list(p.get("steps") or []),
                "baseline": base_pkg,
                "final": fin_pkg,
                "entrance_changed": entrance_changed,
                "entrance_annotations": entrance_annotations,
                "defects": pkg_defects,
            }
        )

    source_context = package_source_context(
        session_dir=session_abs,
        raw_map=projected,
        packaged_paths=packaged_paths,
        repo_root=repo_root,
        out_dir=resolved_out,
        include_raw_instructions=include_raw_instructions,
    )

    packaged_media_files = sum(len(files) for _, _, files in os.walk(os.path.join(resolved_out, "media")))
    packaged_rounds, rounds_explicit = reconstruct_session_rounds(session_abs, projected, packaged_paths)
    display_profile = resolve_session_display_profile(session_abs, projected, packaged_paths)
    graph_layout = compute_layered_graph_layout(
        list(projected.get("screens") or []), packaged_paths, root_screen=root_screen or None
    )
    screens_total = len(projected.get("screens") or [])
    if len(graph_layout["nodes"]) != screens_total:
        raise AssertionError(f"Graph layout node count ({len(graph_layout['nodes'])}) != screens_total ({screens_total}).")

    model: dict[str, Any] = {
        "session_id": projected.get("session_id") or os.path.basename(session_abs),
        "app_name": sanitize_display_label(projected.get("app_name") or "Application", "Application"),
        "platform": projected.get("platform") or "",
        "root_screen": root_screen,
        "discovery_sources": list(projected.get("discovery_sources") or []),
        "generated_at": utc_now_iso(),
        "device_display": display_profile,
        "screens": list(projected.get("screens") or []),
        "paths": packaged_paths,
        "rounds": packaged_rounds,
        "rounds_explicit": rounds_explicit,
        "graph_layout": graph_layout,
        "stats": {
            "screens_total": screens_total,
            "paths_total": len(packaged_paths),
            "paths_passed": passed_paths,
            "defects_total": total_defects,
            "defects_fixed": fixed_defects,
            "defects_static": static_defects,
            "defects_motion": motion_defects,
            "rounds_total": len(packaged_rounds),
            "rounds_refined": sum(1 for r in packaged_rounds if r.get("refined")),
            "packaged_media_files": packaged_media_files,
        },
    }
    if source_context is not None:
        model["source_context"] = source_context

    index_path = os.path.join(resolved_out, "index.html")
    summary_path = os.path.join(resolved_out, "summary.md")
    manifest_path = os.path.join(resolved_out, "manifest.json")

    with open(index_path, "w", encoding="utf-8") as fh:
        fh.write(inject_source_html(render_offline_html(model), model))
    with open(summary_path, "w", encoding="utf-8") as fh:
        fh.write(render_summary_markdown(model))

    manifest = {
        "session_id": model["session_id"],
        "report_dir": resolved_out,
        "index_html": index_path,
        "summary_md": summary_path,
        "stats": model["stats"],
    }
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
        fh.write("\n")

    write_session_manifest(session_abs)

    resolved_pointer: str | None = None
    if latest_pointer:
        resolved_pointer = write_latest_pointer(latest_pointer, index_path)
    elif os.path.basename(os.path.dirname(session_abs)) == "runs":
        default_ptr = os.path.abspath(os.path.join(session_abs, "..", "..", "latest-report.html"))
        resolved_pointer = write_latest_pointer(default_ptr, index_path)

    return {
        "index_html": index_path,
        "summary_md": summary_path,
        "manifest_json": manifest_path,
        "latest_pointer": resolved_pointer,
        "stats": model["stats"],
    }
