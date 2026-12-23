"""Exploration state graph (`exploration_map.json` v2) mutations."""

from __future__ import annotations

import json
import os
from typing import Any

from _autorefine.common import utc_now_iso, validate_slug
from _autorefine.map.schema import (
    ENTRY_NODE_ID,
    MAP_SCHEMA_VERSION,
    VALID_EDGE_KINDS,
    VALID_EDGE_STATUSES,
    clean_behavior_id_list,
    find_edge,
    load_map,
    normalize_capture_ref,
    normalize_surface,
    save_map,
    validate_screen_id,
)
from _autorefine.map.validation import validate_map, validate_map_data


def init_exploration_map(map_path: str, *, force: bool = False) -> dict[str, Any]:
    """Initialize `<session_dir>/exploration_map.json` v2 with the permanent virtual `entry` node."""
    now = utc_now_iso()
    if os.path.isfile(map_path) and not force:
        payload = load_map(map_path)
        payload["schema_version"] = MAP_SCHEMA_VERSION
        payload["entry_node_id"] = ENTRY_NODE_ID
        nodes = payload.setdefault("nodes", [])
        if not any(isinstance(n, dict) and n.get("id") == ENTRY_NODE_ID for n in nodes):
            nodes.insert(0, {"id": ENTRY_NODE_ID, "kind": "entry"})
        payload.setdefault("edges", [])
        payload.setdefault("created_at", now)
        save_map(map_path, payload)
        return payload

    payload: dict[str, Any] = {
        "schema_version": MAP_SCHEMA_VERSION,
        "entry_node_id": ENTRY_NODE_ID,
        "created_at": now,
        "updated_at": now,
        "nodes": [{"id": ENTRY_NODE_ID, "kind": "entry"}],
        "edges": [],
    }
    save_map(map_path, payload)
    return payload


def upsert_node(
    map_path: str,
    *,
    node_id: str,
    screen: str,
    title: str | None = None,
    environment: dict[str, Any] | None = None,
    dataset_id: str | None = None,
) -> dict[str, Any]:
    """Create or update a state node `(screen, environment, dataset_id)` in `exploration_map.json`."""
    nid = validate_slug(node_id, "node_id")
    if nid == ENTRY_NODE_ID:
        raise ValueError(f"Node id '{ENTRY_NODE_ID}' is reserved for the permanent virtual entry node.")
    clean_screen = validate_screen_id(screen, "screen")
    if environment is not None and not isinstance(environment, dict):
        raise ValueError("environment must be a JSON object.")

    data = load_map(map_path) if os.path.isfile(map_path) else init_exploration_map(map_path)
    nodes: list[dict[str, Any]] = data.setdefault("nodes", [{"id": ENTRY_NODE_ID, "kind": "entry"}])
    existing = next((n for n in nodes if isinstance(n, dict) and n.get("id") == nid), None)

    clean_ds = str(dataset_id).strip() if dataset_id is not None and str(dataset_id).strip() else None
    if existing is None:
        entry: dict[str, Any] = {
            "id": nid,
            "kind": "state",
            "screen": clean_screen,
            "environment": dict(environment or {}),
            "dataset_id": clean_ds,
        }
        if title and title.strip():
            entry["title"] = title.strip()
        nodes.append(entry)
    else:
        existing["kind"] = "state"
        existing["screen"] = clean_screen
        if title is not None and title.strip():
            existing["title"] = title.strip()
        if environment is not None:
            existing["environment"] = dict(environment)
        else:
            existing.setdefault("environment", {})
        if dataset_id is not None:
            existing["dataset_id"] = clean_ds
        entry = existing

    save_map(map_path, data)
    return entry


def delete_node(map_path: str, node_id: str) -> dict[str, Any]:
    """Delete an unreferenced state node (virtual `entry` cannot be deleted)."""
    nid = validate_slug(node_id, "node_id")
    if nid == ENTRY_NODE_ID:
        raise ValueError(f"Cannot delete permanent virtual entry node '{ENTRY_NODE_ID}'.")
    data = load_map(map_path)
    nodes = data.get("nodes") or []
    if not any(isinstance(n, dict) and n.get("id") == nid for n in nodes):
        raise KeyError(f"Exploration node not found: {nid}")
    for edge in data.get("edges") or []:
        if isinstance(edge, dict) and (edge.get("from") == nid or edge.get("to") == nid):
            raise ValueError(f"Cannot delete node '{nid}'; still referenced by edge '{edge.get('id')}'.")
    data["nodes"] = [n for n in nodes if not (isinstance(n, dict) and n.get("id") == nid)]
    save_map(map_path, data)
    return {"deleted_node": nid, "remaining_nodes": len(data["nodes"]) - 1}


def upsert_edge(
    map_path: str,
    *,
    edge_id: str,
    kind: str,
    from_node: str,
    to_node: str,
    action: str | None = None,
    surface: dict[str, str] | None = None,
    delta: dict[str, Any] | None = None,
    dataset_id: str | None = None,
    behavior_ids: list[str] | None = None,
    status: str = "pending",
    source_capture: str | dict[str, Any] | None = None,
    initial_capture: str | dict[str, Any] | None = None,
    final_capture: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create or update a typed edge in `exploration_map.json` v2."""
    eid = validate_slug(edge_id, "edge_id")
    if kind not in VALID_EDGE_KINDS:
        raise ValueError(f"Invalid edge kind '{kind}'; expected one of {VALID_EDGE_KINDS}")
    if status not in VALID_EDGE_STATUSES:
        raise ValueError(f"Invalid edge status '{status}'; expected one of {VALID_EDGE_STATUSES}")
    u = validate_slug(from_node, "from")
    v = validate_slug(to_node, "to")

    data = load_map(map_path)
    node_ids = {str(n.get("id")) for n in (data.get("nodes") or []) if isinstance(n, dict)}
    if u not in node_ids:
        raise ValueError(f"Edge '{eid}' references unknown from node '{u}'.")
    if v not in node_ids:
        raise ValueError(f"Edge '{eid}' references unknown to node '{v}'.")

    if kind == "launch" and u != ENTRY_NODE_ID:
        raise ValueError(f"Launch edge '{eid}' must start from '{ENTRY_NODE_ID}'.")
    if kind != "launch" and (u == ENTRY_NODE_ID or v == ENTRY_NODE_ID):
        raise ValueError(f"Non-launch edge '{eid}' cannot connect directly to '{ENTRY_NODE_ID}'.")
    if kind == "environment_change" and (not isinstance(delta, dict) or not delta):
        raise ValueError(f"Edge '{eid}' (environment_change) requires a non-empty delta object.")
    if kind == "dataset_change" and not (dataset_id and str(dataset_id).strip()):
        raise ValueError(f"Edge '{eid}' (dataset_change) requires a non-empty dataset_id.")

    edges: list[dict[str, Any]] = data.setdefault("edges", [])
    existing = next((e for e in edges if isinstance(e, dict) and e.get("id") == eid), None)

    norm_surface = normalize_surface(surface) if surface is not None else None
    norm_behaviors = clean_behavior_id_list(behavior_ids) if behavior_ids is not None else None

    if existing is None:
        entry: dict[str, Any] = {
            "id": eid,
            "kind": kind,
            "from": u,
            "to": v,
            "behavior_ids": norm_behaviors or [],
            "status": status,
        }
        if action and action.strip():
            entry["action"] = action.strip()
        if norm_surface is not None:
            entry["surface"] = norm_surface
        if delta is not None:
            entry["delta"] = dict(delta)
        if dataset_id and str(dataset_id).strip():
            entry["dataset_id"] = str(dataset_id).strip()
        if source_capture is not None:
            entry["source_capture"] = normalize_capture_ref(source_capture)
        if initial_capture is not None:
            entry["initial_capture"] = normalize_capture_ref(initial_capture)
        if final_capture is not None:
            entry["final_capture"] = normalize_capture_ref(final_capture)
        edges.append(entry)
    else:
        existing.update({"kind": kind, "from": u, "to": v, "status": status})
        if action is not None:
            if action.strip():
                existing["action"] = action.strip()
            else:
                existing.pop("action", None)
        if norm_surface is not None:
            existing["surface"] = norm_surface
        if delta is not None:
            existing["delta"] = dict(delta)
        if dataset_id is not None:
            if str(dataset_id).strip():
                existing["dataset_id"] = str(dataset_id).strip()
            else:
                existing.pop("dataset_id", None)
        if norm_behaviors is not None:
            existing["behavior_ids"] = norm_behaviors
        if source_capture is not None:
            existing["source_capture"] = normalize_capture_ref(source_capture)
        if initial_capture is not None:
            existing["initial_capture"] = normalize_capture_ref(initial_capture)
        if final_capture is not None:
            existing["final_capture"] = normalize_capture_ref(final_capture)
        entry = existing

    save_map(map_path, data)
    return entry


def record_edge_capture(
    map_path: str,
    *,
    edge_id: str,
    slot: str,
    capture: str | dict[str, Any],
    overwrite: bool = False,
) -> dict[str, Any]:
    """Attach a capture reference (`source_capture`, `initial_capture`, or `final_capture`) to an edge."""
    if slot not in ("source_capture", "initial_capture", "final_capture"):
        raise ValueError(f"Invalid capture slot '{slot}'; expected source_capture, initial_capture, or final_capture.")
    data = load_map(map_path)
    edge = find_edge(data, edge_id)
    norm = normalize_capture_ref(capture)
    if norm is None:
        raise ValueError("Capture reference cannot be empty.")
    if slot == "initial_capture" and edge.get("initial_capture") and not overwrite:
        raise ValueError(f"Edge '{edge_id}' already has initial_capture; pass --overwrite to replace it.")
    edge[slot] = norm
    save_map(map_path, data)
    return edge


def set_edge_status(map_path: str, edge_id: str, status: str) -> dict[str, Any]:
    """Update an edge's status after verifying preconditions against sibling behaviors and defects."""
    if status not in VALID_EDGE_STATUSES:
        raise ValueError(f"Invalid edge status '{status}'; expected one of {VALID_EDGE_STATUSES}")
    data = load_map(map_path)
    candidate = json.loads(json.dumps(data))
    edge = find_edge(candidate, edge_id)
    edge["status"] = status
    if status == "passed":
        session_dir = os.path.dirname(os.path.abspath(map_path))
        beh_path = os.path.join(session_dir, "behaviors.json")
        def_path = os.path.join(session_dir, "defects.json")
        # Save temp validation check using validate_map_data with loaded ledgers
        from _autorefine.ledger import load_defects
        from _autorefine.common import load_json

        beh_idx: dict[str, dict[str, Any]] = {}
        if os.path.isfile(beh_path):
            for b in load_json(beh_path).get("behaviors") or []:
                if isinstance(b, dict) and b.get("behavior_id"):
                    beh_idx[str(b["behavior_id"])] = b
        defects = load_defects(def_path) if os.path.isfile(def_path) else []
        diag = validate_map_data(candidate, behaviors_index=beh_idx, defects_list=defects)
        edge_errs = [e for e in diag["errors"] if f"Edge '{edge_id}'" in e]
        if edge_errs:
            raise ValueError("; ".join(edge_errs))
    save_map(map_path, candidate)
    return edge


def delete_edge(map_path: str, edge_id: str, *, prune_orphan_nodes: bool = False) -> dict[str, Any]:
    """Delete an edge while verifying remaining state nodes stay reachable from `entry`."""
    data = load_map(map_path)
    edges = data.get("edges") or []
    idx = next((i for i, e in enumerate(edges) if isinstance(e, dict) and e.get("id") == edge_id), None)
    if idx is None:
        raise KeyError(f"Exploration edge not found: {edge_id}")

    candidate = json.loads(json.dumps(data))
    del candidate["edges"][idx]
    if prune_orphan_nodes:
        from _autorefine.map.validation import reachable_from_entry

        keep = reachable_from_entry(candidate)
        candidate["nodes"] = [
            n for n in (candidate.get("nodes") or []) if isinstance(n, dict) and str(n.get("id")) in keep
        ]
    diag = validate_map_data(candidate)
    if not diag["valid"]:
        raise ValueError(f"Cannot delete edge '{edge_id}': " + "; ".join(diag["errors"]))
    save_map(map_path, candidate)
    return {
        "deleted_edge": edge_id,
        "remaining_edges": len(candidate["edges"]),
        "remaining_nodes": len(candidate["nodes"]) - 1,
    }


def sync_edge_status_from_behaviors(map_path: str, behaviors_path: str, edge_id: str) -> dict[str, Any] | None:
    """Refresh an edge's status from all behaviors linked to `edge_id` without overriding open defects."""
    if not os.path.isfile(map_path) or not os.path.isfile(behaviors_path):
        return None
    from _autorefine.common import load_json
    from _autorefine.ledger import load_defects

    data = load_map(map_path)
    edge = next((e for e in (data.get("edges") or []) if isinstance(e, dict) and e.get("id") == edge_id), None)
    if edge is None:
        return None
    b_list = [
        b
        for b in (load_json(behaviors_path).get("behaviors") or [])
        if isinstance(b, dict) and str(b.get("edge_id") or "") == edge_id
    ]
    if not b_list:
        return edge

    linked_ids = [str(b["behavior_id"]) for b in b_list if b.get("behavior_id")]
    existing_ids = list(edge.get("behavior_ids") or [])
    for bid in linked_ids:
        if bid not in existing_ids:
            existing_ids.append(bid)
    edge["behavior_ids"] = existing_ids

    statuses = {str(b.get("status") or "pending").lower() for b in b_list}
    def_path = os.path.join(os.path.dirname(os.path.abspath(map_path)), "defects.json")
    has_open_defect = any(
        str(d.get("status") or "open").lower() == "open" and edge_id in (d.get("edge_ids") or [])
        for d in (load_defects(def_path) if os.path.isfile(def_path) else [])
    )
    if statuses == {"implemented"} and not has_open_defect:
        edge["status"] = "passed"
    elif "missing" in statuses or "unresolved" in statuses or "under_review" in statuses:
        edge["status"] = "in_progress"
    else:
        edge["status"] = "pending"

    save_map(map_path, data)
    return edge
