"""Project `exploration_map.json` v2 + `defects.json` + `brief.json` into presentation structures for offline HTML/Markdown reports."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json
from _autorefine.ledger import load_defects, normalize_annotations
from _autorefine.map import ENTRY_NODE_ID, extract_capture_settled_frame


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
