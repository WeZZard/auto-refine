"""Exploration state graph v2 schema, mutations, validation, and summary (Layer 2)."""

from __future__ import annotations

import json
import os
import re
from collections import deque
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso, validate_slug
from _autorefine.ledger import load_defects, summarize_defects

MAP_SCHEMA_VERSION = 2
ENTRY_NODE_ID = "entry"
VALID_NODE_KINDS = ("entry", "state")
VALID_EDGE_KINDS = ("launch", "ui_action", "environment_change", "dataset_change")
VALID_EDGE_STATUSES = ("pending", "in_progress", "passed", "deferred", "skipped")
VALID_SURFACE_KINDS = ("accessibility", "responder_chain", "keyboard", "menu", "gesture", "dom", "runtime")
SCREEN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_UNSET: Any = object()


def load_map(path: str) -> dict[str, Any]:
    """Load an `exploration_map.json` file from disk."""
    return load_json(path)


def save_map(path: str, payload: dict[str, Any]) -> None:
    """Atomically write an `exploration_map.json` v2 payload with refreshed `updated_at`."""
    payload["schema_version"], payload["entry_node_id"], payload["updated_at"] = MAP_SCHEMA_VERSION, ENTRY_NODE_ID, utc_now_iso()
    save_json(path, payload)


def validate_screen_id(raw: str | None, field_name: str = "screen") -> str:
    """Validate and return a canonical lowercase ASCII screen slug."""
    sid = str(raw or "").strip()
    if not sid or not SCREEN_ID_RE.match(sid):
        raise ValueError(f"Invalid {field_name} {raw!r}; expected canonical lowercase slug matching ^[a-z][a-z0-9_-]*$.")
    return sid


def normalize_capture_ref(raw: Any) -> str | dict[str, Any] | None:
    """Normalize a capture reference (string path or structured capture span object)."""
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw.strip() or None
    if not isinstance(raw, dict):
        raise ValueError("Capture reference must be a file path string or structured capture object.")
    frames = [str(f).strip() for f in (raw.get("frames") or []) if str(f).strip()]
    settled = str(raw.get("settled_frame") or "").strip() or (frames[-1] if frames else None)
    if settled and not frames:
        frames = [settled]
    span: dict[str, Any] = {k: str(raw[k]).strip() for k in ("run_dir", "case_id", "video", "note") if raw.get(k)}
    if frames:
        span["frames"] = frames
    if settled:
        span["settled_frame"] = settled
    span.update({k: float(raw[k]) for k in ("clip_start_sec", "clip_end_sec") if raw.get(k) is not None})
    return span or None


def extract_capture_frames(capture: Any) -> list[str]:
    """Return ordered frame paths from a capture string or structured capture span."""
    if isinstance(capture, str) and capture.strip():
        return [capture.strip()]
    if isinstance(capture, dict):
        if frames := [str(f).strip() for f in (capture.get("frames") or []) if str(f).strip()]:
            return frames
        if settled := str(capture.get("settled_frame") or capture.get("frame") or "").strip():
            return [settled]
    return []


def extract_capture_settled_frame(capture: Any) -> str | None:
    """Return the representative settled frame path from a capture string or structured span."""
    if isinstance(capture, dict) and (settled := str(capture.get("settled_frame") or capture.get("frame") or "").strip()):
        return settled
    return frames[-1] if (frames := extract_capture_frames(capture)) else None


def _find_by_id(items: Any, item_id: str, label: str) -> dict[str, Any]:
    for item in items or []:
        if isinstance(item, dict) and item.get("id") == item_id:
            return item
    raise KeyError(f"Exploration {label} not found: {item_id}")


def find_node(data: dict[str, Any], node_id: str) -> dict[str, Any]:
    """Locate a node by `id` or raise KeyError."""
    return _find_by_id(data.get("nodes"), node_id, "node")


def find_edge(data: dict[str, Any], edge_id: str) -> dict[str, Any]:
    """Locate an edge by `id` or raise KeyError."""
    return _find_by_id(data.get("edges"), edge_id, "edge")


def normalize_surface(raw: Any) -> dict[str, str] | None:
    """Normalize an interaction surface descriptor `{kind, target}`."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("edge.surface must be a JSON object with 'kind' and 'target'.")
    kind, target = str(raw.get("kind") or "").strip().lower(), str(raw.get("target") or "").strip()
    if not kind or not target:
        raise ValueError(f"edge.surface.{'kind' if not kind else 'target'} must be non-empty.")
    return {"kind": kind, "target": target}


def clean_behavior_id_list(raw_ids: list[str] | None) -> list[str]:
    """Validate and deduplicate behavior IDs attached to an edge."""
    out: list[str] = []
    for raw in raw_ids or []:
        if (s := str(raw or "").strip()) and (bid := validate_slug(s, "behavior_ids")) not in out:
            out.append(bid)
    return out


def _load_session_ledgers(map_path: str, behaviors_path: str | None = None, defects_path: str | None = None) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    session_dir = os.path.dirname(os.path.abspath(map_path))
    b_path, d_path = behaviors_path or os.path.join(session_dir, "behaviors.json"), defects_path or os.path.join(session_dir, "defects.json")
    beh_idx = {str(b["behavior_id"]): b for b in (load_json(b_path).get("behaviors") or []) if isinstance(b, dict) and b.get("behavior_id")} if os.path.isfile(b_path) else {}
    return beh_idx, (load_defects(d_path) if os.path.isfile(d_path) else [])


def _edge_invariant_errors(eid: str, kind: str, u: str, v: str, delta: Any, dataset_id: Any) -> list[str]:
    errs: list[str] = []
    if kind == "launch":
        if u != ENTRY_NODE_ID:
            errs.append(f"Launch edge '{eid}' must start at '{ENTRY_NODE_ID}' (got '{u}').")
        if v == ENTRY_NODE_ID:
            errs.append(f"Launch edge '{eid}' cannot target '{ENTRY_NODE_ID}'.")
    elif u == ENTRY_NODE_ID or v == ENTRY_NODE_ID:
        errs.append(f"Edge '{eid}' (kind='{kind}') cannot connect directly to virtual '{ENTRY_NODE_ID}'.")
    if kind == "environment_change" and (not isinstance(delta, dict) or not delta):
        errs.append(f"Edge '{eid}' (kind='environment_change') requires a non-empty 'delta' object.")
    if kind == "dataset_change" and not str(dataset_id or "").strip():
        errs.append(f"Edge '{eid}' (kind='dataset_change') requires a non-empty 'dataset_id'.")
    return errs


def init_exploration_map(map_path: str, *, force: bool = False) -> dict[str, Any]:
    """Initialize `<session_dir>/exploration_map.json` v2 with the permanent virtual `entry` node."""
    now = utc_now_iso()
    payload = load_map(map_path) if (os.path.isfile(map_path) and not force) else {"created_at": now, "nodes": [], "edges": []}
    nodes = payload.setdefault("nodes", [])
    if not any(isinstance(n, dict) and n.get("id") == ENTRY_NODE_ID for n in nodes):
        nodes.insert(0, {"id": ENTRY_NODE_ID, "kind": "entry"})
    payload.setdefault("edges", [])
    payload.setdefault("created_at", now)
    save_map(map_path, payload)
    return payload


def upsert_node(
    map_path: str, *, node_id: str, screen: str, title: str | None = None,
    environment: dict[str, Any] | None = None, dataset_id: str | None = None,
) -> dict[str, Any]:
    """Create or update a state node `(screen, environment, dataset_id)` in `exploration_map.json`."""
    if (nid := validate_slug(node_id, "node_id")) == ENTRY_NODE_ID:
        raise ValueError(f"Node id '{ENTRY_NODE_ID}' is reserved for the permanent virtual entry node.")
    clean_screen = validate_screen_id(screen, "screen")
    if environment is not None and not isinstance(environment, dict):
        raise ValueError("environment must be a JSON object.")

    data = load_map(map_path) if os.path.isfile(map_path) else init_exploration_map(map_path)
    nodes: list[dict[str, Any]] = data.setdefault("nodes", [{"id": ENTRY_NODE_ID, "kind": "entry"}])
    clean_ds = str(dataset_id).strip() if dataset_id is not None and str(dataset_id).strip() else None
    if (entry := next((n for n in nodes if isinstance(n, dict) and n.get("id") == nid), None)) is None:
        entry = {"id": nid, "kind": "state", "screen": clean_screen, "environment": dict(environment or {}), "dataset_id": clean_ds}
        nodes.append(entry)
    else:
        entry.update({"kind": "state", "screen": clean_screen, "environment": dict(environment) if environment is not None else entry.get("environment") or {}})
        if dataset_id is not None:
            entry["dataset_id"] = clean_ds
    if title and title.strip():
        entry["title"] = title.strip()
    save_map(map_path, data)
    return entry


def delete_node(map_path: str, node_id: str) -> dict[str, Any]:
    """Delete an unreferenced state node (virtual `entry` cannot be deleted)."""
    if (nid := validate_slug(node_id, "node_id")) == ENTRY_NODE_ID:
        raise ValueError(f"Cannot delete permanent virtual entry node '{ENTRY_NODE_ID}'.")
    data = load_map(map_path)
    find_node(data, nid)
    for edge in data.get("edges") or []:
        if isinstance(edge, dict) and nid in (edge.get("from"), edge.get("to")):
            raise ValueError(f"Cannot delete node '{nid}'; still referenced by edge '{edge.get('id')}'.")
    data["nodes"] = [n for n in (data.get("nodes") or []) if not (isinstance(n, dict) and n.get("id") == nid)]
    save_map(map_path, data)
    return {"deleted_node": nid, "remaining_nodes": len(data["nodes"]) - 1}


def upsert_edge(
    map_path: str, *, edge_id: str, kind: str, from_node: str, to_node: str,
    action: str | None = None, surface: dict[str, str] | None = None, delta: dict[str, Any] | None = None,
    dataset_id: str | None = None, behavior_ids: list[str] | None = None, status: str = "pending",
    source_capture: Any = _UNSET, initial_capture: Any = _UNSET, final_capture: Any = _UNSET,
) -> dict[str, Any]:
    """Create or update a typed edge in `exploration_map.json` v2."""
    eid = validate_slug(edge_id, "edge_id")
    if kind not in VALID_EDGE_KINDS or status not in VALID_EDGE_STATUSES:
        raise ValueError(f"Invalid edge {'kind' if kind not in VALID_EDGE_KINDS else 'status'} '{kind if kind not in VALID_EDGE_KINDS else status}'; expected one of {VALID_EDGE_KINDS if kind not in VALID_EDGE_KINDS else VALID_EDGE_STATUSES}")
    u, v = validate_slug(from_node, "from"), validate_slug(to_node, "to")

    data = load_map(map_path)
    node_ids = {str(n.get("id")) for n in (data.get("nodes") or []) if isinstance(n, dict)}
    for role, nid in (("from", u), ("to", v)):
        if nid not in node_ids:
            raise ValueError(f"Edge '{eid}' references unknown {role} node '{nid}'.")
    if errs := _edge_invariant_errors(eid, kind, u, v, delta, dataset_id):
        raise ValueError(errs[0])

    edges: list[dict[str, Any]] = data.setdefault("edges", [])
    if (entry := next((e for e in edges if isinstance(e, dict) and e.get("id") == eid), None)) is None:
        entry = {"id": eid, "behavior_ids": []}
        edges.append(entry)

    entry.update({"kind": kind, "from": u, "to": v, "status": status})
    for key, val in (("action", action), ("dataset_id", dataset_id)):
        if val is not None:
            entry[key] = stripped if (stripped := str(val).strip()) else entry.pop(key, None)
            if not stripped:
                entry.pop(key, None)
    for key, val in (
        ("surface", normalize_surface(surface) if surface is not None else None),
        ("delta", dict(delta) if delta is not None else None),
        ("behavior_ids", clean_behavior_id_list(behavior_ids) if behavior_ids is not None else None),
    ):
        if val is not None:
            entry[key] = val
    for key, raw_capture in (
        ("source_capture", source_capture),
        ("initial_capture", initial_capture),
        ("final_capture", final_capture),
    ):
        if raw_capture is not _UNSET:
            entry[key] = normalize_capture_ref(raw_capture)

    save_map(map_path, data)
    return entry


def record_edge_capture(map_path: str, *, edge_id: str, slot: str, capture: str | dict[str, Any], overwrite: bool = False) -> dict[str, Any]:
    """Attach a capture reference (`source_capture`, `initial_capture`, or `final_capture`) to an edge."""
    if slot not in ("source_capture", "initial_capture", "final_capture"):
        raise ValueError(f"Invalid capture slot '{slot}'; expected source_capture, initial_capture, or final_capture.")
    data = load_map(map_path)
    edge = find_edge(data, edge_id)
    if (norm := normalize_capture_ref(capture)) is None:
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
    candidate = json.loads(json.dumps(load_map(map_path)))
    edge = find_edge(candidate, edge_id)
    edge["status"] = status
    if status == "passed":
        beh_idx, defects = _load_session_ledgers(map_path)
        diag = validate_map_data(candidate, behaviors_index=beh_idx, defects_list=defects)
        if edge_errs := [e for e in diag["errors"] if f"Edge '{edge_id}'" in e]:
            raise ValueError("; ".join(edge_errs))
    save_map(map_path, candidate)
    return edge


def delete_edge(map_path: str, edge_id: str, *, prune_orphan_nodes: bool = False) -> dict[str, Any]:
    """Delete an edge while verifying remaining state nodes stay reachable from `entry`."""
    candidate = json.loads(json.dumps(load_map(map_path)))
    edges = candidate.get("edges") or []
    if (idx := next((i for i, e in enumerate(edges) if isinstance(e, dict) and e.get("id") == edge_id), None)) is None:
        raise KeyError(f"Exploration edge not found: {edge_id}")
    del edges[idx]
    if prune_orphan_nodes:
        keep = reachable_from_entry(candidate)
        candidate["nodes"] = [n for n in (candidate.get("nodes") or []) if isinstance(n, dict) and str(n.get("id")) in keep]
    if not (diag := validate_map_data(candidate))["valid"]:
        raise ValueError(f"Cannot delete edge '{edge_id}': " + "; ".join(diag["errors"]))
    save_map(map_path, candidate)
    return {"deleted_edge": edge_id, "remaining_edges": len(edges), "remaining_nodes": len(candidate["nodes"]) - 1}


def sync_edge_status_from_behaviors(map_path: str, behaviors_path: str, edge_id: str) -> dict[str, Any] | None:
    """Refresh an edge's status from all behaviors linked to `edge_id` without overriding open defects."""
    if not os.path.isfile(map_path) or not os.path.isfile(behaviors_path):
        return None
    data = load_map(map_path)
    if (edge := next((e for e in (data.get("edges") or []) if isinstance(e, dict) and e.get("id") == edge_id), None)) is None:
        return None
    if not (b_list := [b for b in (load_json(behaviors_path).get("behaviors") or []) if isinstance(b, dict) and str(b.get("edge_id") or "") == edge_id]):
        return edge

    edge["behavior_ids"] = list(dict.fromkeys([*(edge.get("behavior_ids") or []), *(str(b["behavior_id"]) for b in b_list if b.get("behavior_id"))]))
    statuses = {str(b.get("status") or "pending").lower() for b in b_list}
    _, defects = _load_session_ledgers(map_path, behaviors_path=behaviors_path)
    has_open_defect = any(str(d.get("status") or "open").lower() == "open" and edge_id in (d.get("edge_ids") or []) for d in defects)
    edge["status"] = "passed" if (statuses == {"implemented"} and not has_open_defect) else ("in_progress" if statuses & {"missing", "unresolved", "under_review"} else "pending")
    save_map(map_path, data)
    return edge


def reachable_from_entry(data: dict[str, Any], *, exclude_edge_id: str | None = None) -> set[str]:
    """Return all node IDs forward-reachable from the permanent virtual `entry` node."""
    adj: dict[str, set[str]] = {}
    for edge in data.get("edges") or []:
        if isinstance(edge, dict) and (exclude_edge_id is None or edge.get("id") != exclude_edge_id):
            if (u := str(edge.get("from") or "").strip()) and (v := str(edge.get("to") or "").strip()):
                adj.setdefault(u, set()).add(v)
    visited, queue = {ENTRY_NODE_ID}, deque([ENTRY_NODE_ID])
    while queue:
        for nxt in adj.get(queue.popleft(), ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def _validate_slug_unique(item: Any, field: str, seen: Any, dup_label: str, errors: list[str]) -> str | None:
    if not isinstance(item, dict):
        errors.append(f"{field.split('.')[0]} must be an object.")
        return None
    try:
        sid = validate_slug(str(item.get("id") or "").strip(), field)
    except ValueError as exc:
        errors.append(str(exc))
        return None
    if sid in seen:
        errors.append(f"Duplicate {dup_label} '{sid}' in {dup_label.split()[0]}s[].")
        return None
    return sid


def validate_map_data(
    data: dict[str, Any], *, behaviors_index: dict[str, dict[str, Any]] | None = None, defects_list: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate `exploration_map.json` v2 invariants and single-root reachability from `entry`."""
    errors: list[str] = []
    if (version := data.get("schema_version")) != MAP_SCHEMA_VERSION:
        errors.append(f"Expected schema_version={MAP_SCHEMA_VERSION}, got {version!r}.")
    if (entry_id := str(data.get("entry_node_id") or "").strip()) != ENTRY_NODE_ID:
        errors.append(f"Expected entry_node_id={ENTRY_NODE_ID!r}, got {entry_id!r}.")
    if not isinstance(nodes_raw := data.get("nodes"), list):
        errors.append("'nodes' must be a list.")
        nodes_raw = []
    node_ids, node_map, screens, has_entry = [], {}, set(), False
    for idx, node in enumerate(nodes_raw):
        if (nid := _validate_slug_unique(node, f"nodes[{idx}].id", node_map, "node id", errors)) is None:
            continue
        if (kind := str(node.get("kind") or "").strip()) not in VALID_NODE_KINDS:
            errors.append(f"Node '{nid}' has invalid kind {kind!r}; expected one of {VALID_NODE_KINDS}.")
            continue
        if nid == ENTRY_NODE_ID or kind == "entry":
            if nid != ENTRY_NODE_ID or kind != "entry":
                errors.append(f"Virtual entry node must have id='{ENTRY_NODE_ID}' and kind='entry'.")
            errors.extend(f"Virtual entry node '{ENTRY_NODE_ID}' must not set '{f}'." for f in ("screen", "environment", "dataset_id") if node.get(f) is not None)
            has_entry = True
        else:
            try:
                screens.add(validate_screen_id(node.get("screen"), f"nodes[{nid}].screen"))
            except ValueError as exc:
                errors.append(f"Node '{nid}': {exc}")
            if node.get("environment") is not None and not isinstance(node.get("environment"), dict):
                errors.append(f"Node '{nid}': 'environment' must be a JSON object.")
            if node.get("dataset_id") is not None and not isinstance(node.get("dataset_id"), str):
                errors.append(f"Node '{nid}': 'dataset_id' must be a string or null.")
        node_ids.append(nid)
        node_map[nid] = node
    if not has_entry:
        errors.append(f"Missing permanent virtual entry node {{'id': '{ENTRY_NODE_ID}', 'kind': 'entry'}}.")

    if not isinstance(edges_raw := data.get("edges"), list):
        errors.append("'edges' must be a list.")
        edges_raw = []
    open_defects_by_edge: dict[str, list[str]] = {}
    for d in defects_list or []:
        if isinstance(d, dict) and str(d.get("status") or "open").lower() == "open":
            for eid in d.get("edge_ids") or []:
                open_defects_by_edge.setdefault(str(eid), []).append(str(d.get("defect_id") or "<unknown>"))
    edge_ids, beh_idx = set(), behaviors_index or {}
    for idx, edge in enumerate(edges_raw):
        if (eid := _validate_slug_unique(edge, f"edges[{idx}].id", edge_ids, "edge id", errors)) is None:
            continue
        edge_ids.add(eid)
        if (kind := str(edge.get("kind") or "").strip()) not in VALID_EDGE_KINDS:
            errors.append(f"Edge '{eid}' has invalid kind {kind!r}; expected one of {VALID_EDGE_KINDS}.")
        if (status := str(edge.get("status") or "pending").strip()) not in VALID_EDGE_STATUSES:
            errors.append(f"Edge '{eid}' has invalid status {status!r}; expected one of {VALID_EDGE_STATUSES}.")
        u, v = str(edge.get("from") or "").strip(), str(edge.get("to") or "").strip()
        errors.extend(f"Edge '{eid}' references unknown '{role}' node '{nid}'." for role, nid in (("from", u), ("to", v)) if nid not in node_map)
        errors.extend(_edge_invariant_errors(eid, kind, u, v, edge.get("delta"), edge.get("dataset_id")))
        if status == "passed":
            if eid in open_defects_by_edge:
                errors.append(f"Edge '{eid}' cannot have status='passed' while open defects reference it: {open_defects_by_edge[eid]}.")
            errors.extend(
                f"Edge '{eid}' cannot have status='passed' while behavior '{bid}' has status='{b_obj.get('status')}'."
                for bid in (edge.get("behavior_ids") or [])
                if (b_obj := beh_idx.get(str(bid))) is not None and str(b_obj.get("status") or "pending") != "implemented"
            )

    reachable = reachable_from_entry(data) if has_entry else set()
    state_node_ids = [nid for nid in node_ids if nid != ENTRY_NODE_ID]
    if unreachable_nodes := [nid for nid in state_node_ids if nid not in reachable]:
        errors.append(f"Unreachable state nodes from '{ENTRY_NODE_ID}': {unreachable_nodes}.")
    dedup_errors = list(dict.fromkeys(errors))
    return {
        "valid": not dedup_errors, "schema_version": version, "entry_node_id": ENTRY_NODE_ID,
        "node_count": len(state_node_ids), "screen_count": len(screens), "edge_count": len(edge_ids),
        "reachable_count": len(reachable - {ENTRY_NODE_ID}), "unreachable_nodes": unreachable_nodes, "errors": dedup_errors,
    }


def validate_map(map_path: str, *, behaviors_path: str | None = None, defects_path: str | None = None) -> dict[str, Any]:
    """Load and validate an `exploration_map.json` v2 file alongside sibling `behaviors.json` / `defects.json`."""
    beh_idx, defects = _load_session_ledgers(map_path, behaviors_path=behaviors_path, defects_path=defects_path)
    return validate_map_data(load_map(map_path), behaviors_index=beh_idx, defects_list=defects)


def summarize_map(map_path: str) -> dict[str, Any]:
    """Compute node, screen, edge, and defect coverage summary for `exploration_map.json` v2."""
    data, diag = load_map(map_path), validate_map(map_path)
    nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict) and n.get("id") != ENTRY_NODE_ID]
    edges = [e for e in (data.get("edges") or []) if isinstance(e, dict)]
    screens = sorted({str(n.get("screen") or "") for n in nodes if n.get("screen")})
    edges_by_status, edges_by_kind = {k: 0 for k in VALID_EDGE_STATUSES}, {k: 0 for k in VALID_EDGE_KINDS}
    for edge in edges:
        st, kd = str(edge.get("status") or "pending"), str(edge.get("kind") or "ui_action")
        edges_by_status[st], edges_by_kind[kd] = edges_by_status.get(st, 0) + 1, edges_by_kind.get(kd, 0) + 1
    next_pending_edge = next((str(e.get("id") or "") for e in edges if str(e.get("status") or "pending") in ("pending", "in_progress")), None)
    out: dict[str, Any] = {
        "schema_version": data.get("schema_version"), "entry_node_id": ENTRY_NODE_ID, "valid": diag["valid"],
        "validation_errors": diag["errors"], "unreachable_nodes": diag["unreachable_nodes"], "node_count": len(nodes),
        "screen_count": len(screens), "screens": screens, "edge_count": len(edges),
        "edges_by_status": edges_by_status, "edges_by_kind": edges_by_kind, "next_pending_edge": next_pending_edge,
    }
    if os.path.isfile(defects_path := os.path.join(os.path.dirname(os.path.abspath(map_path)), "defects.json")):
        ds = summarize_defects(defects_path)
        out.update({"defect_count": ds["total"], "defects_by_status": ds["by_status"], "defects_by_category": ds["by_category"]})
    return out
