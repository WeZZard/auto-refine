"""Exploration state graph v2 schema, mutations, validation, and summary (Layer 2)."""

from __future__ import annotations

import json
import os
import re
from collections import deque
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso, validate_slug
from _autorefine.ledger import load_defects, summarize_defects

# --- map/schema.py ---

MAP_SCHEMA_VERSION = 2
ENTRY_NODE_ID = "entry"
VALID_NODE_KINDS = ("entry", "state")
VALID_EDGE_KINDS = ("launch", "ui_action", "environment_change", "dataset_change")
VALID_EDGE_STATUSES = ("pending", "in_progress", "passed", "deferred", "skipped")
VALID_SURFACE_KINDS = ("accessibility", "responder_chain", "keyboard", "menu", "gesture", "dom", "runtime")
SCREEN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


def load_map(path: str) -> dict[str, Any]:
    """Load an `exploration_map.json` file from disk."""
    return load_json(path)


def save_map(path: str, payload: dict[str, Any]) -> None:
    """Atomically write an `exploration_map.json` v2 payload to disk with refreshed `updated_at`."""
    payload["schema_version"] = MAP_SCHEMA_VERSION
    payload["entry_node_id"] = ENTRY_NODE_ID
    payload["updated_at"] = utc_now_iso()
    save_json(path, payload)


def validate_screen_id(raw: str | None, field_name: str = "screen") -> str:
    """Validate and return a canonical lowercase ASCII screen slug."""
    sid = str(raw or "").strip()
    if not sid or not SCREEN_ID_RE.match(sid):
        raise ValueError(
            f"Invalid {field_name} {raw!r}; expected canonical lowercase slug matching ^[a-z][a-z0-9_-]*$."
        )
    return sid


def normalize_capture_ref(raw: Any) -> str | dict[str, Any] | None:
    """Normalize a capture reference (string path or structured capture span object)."""
    if raw is None:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    if isinstance(raw, dict):
        frames = [str(f).strip() for f in (raw.get("frames") or []) if str(f).strip()]
        settled = str(raw.get("settled_frame") or "").strip() or (frames[-1] if frames else None)
        if settled and not frames:
            frames = [settled]
        span: dict[str, Any] = {}
        if raw.get("run_dir"):
            span["run_dir"] = str(raw["run_dir"]).strip()
        if raw.get("case_id"):
            span["case_id"] = str(raw["case_id"]).strip()
        if frames:
            span["frames"] = frames
        if settled:
            span["settled_frame"] = settled
        if raw.get("video"):
            span["video"] = str(raw["video"]).strip()
        if raw.get("clip_start_sec") is not None:
            span["clip_start_sec"] = float(raw["clip_start_sec"])
        if raw.get("clip_end_sec") is not None:
            span["clip_end_sec"] = float(raw["clip_end_sec"])
        if raw.get("note"):
            span["note"] = str(raw["note"]).strip()
        return span or None
    raise ValueError("Capture reference must be a file path string or structured capture object.")


def extract_capture_frames(capture: Any) -> list[str]:
    """Return ordered frame paths from a capture string or structured capture span."""
    if isinstance(capture, str) and capture.strip():
        return [capture.strip()]
    if isinstance(capture, dict):
        frames = [str(f).strip() for f in (capture.get("frames") or []) if str(f).strip()]
        if frames:
            return frames
        settled = str(capture.get("settled_frame") or capture.get("frame") or "").strip()
        return [settled] if settled else []
    return []


def extract_capture_settled_frame(capture: Any) -> str | None:
    """Return the representative settled frame path from a capture string or structured span."""
    if isinstance(capture, str) and capture.strip():
        return capture.strip()
    if isinstance(capture, dict):
        settled = str(capture.get("settled_frame") or capture.get("frame") or "").strip()
        if settled:
            return settled
        frames = extract_capture_frames(capture)
        return frames[-1] if frames else None
    return None


def find_node(data: dict[str, Any], node_id: str) -> dict[str, Any]:
    """Locate a node by `id` or raise KeyError."""
    for node in data.get("nodes") or []:
        if isinstance(node, dict) and node.get("id") == node_id:
            return node
    raise KeyError(f"Exploration node not found: {node_id}")


def find_edge(data: dict[str, Any], edge_id: str) -> dict[str, Any]:
    """Locate an edge by `id` or raise KeyError."""
    for edge in data.get("edges") or []:
        if isinstance(edge, dict) and edge.get("id") == edge_id:
            return edge
    raise KeyError(f"Exploration edge not found: {edge_id}")


def normalize_surface(raw: Any) -> dict[str, str] | None:
    """Normalize an interaction surface descriptor `{kind, target}`."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("edge.surface must be a JSON object with 'kind' and 'target'.")
    kind = str(raw.get("kind") or "").strip().lower()
    target = str(raw.get("target") or "").strip()
    if not kind:
        raise ValueError("edge.surface.kind must be non-empty.")
    if not target:
        raise ValueError("edge.surface.target must be non-empty.")
    return {"kind": kind, "target": target}


def clean_behavior_id_list(raw_ids: list[str] | None) -> list[str]:
    """Validate and deduplicate behavior IDs attached to an edge."""
    out: list[str] = []
    for raw in raw_ids or []:
        s = str(raw or "").strip()
        if not s:
            continue
        bid = validate_slug(s, "behavior_ids")
        if bid not in out:
            out.append(bid)
    return out


# --- map/mutations.py ---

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


# --- map/validation.py ---

def reachable_from_entry(
    data: dict[str, Any],
    *,
    exclude_edge_id: str | None = None,
) -> set[str]:
    """Return all node IDs forward-reachable from the permanent virtual `entry` node."""
    adj: dict[str, set[str]] = {}
    for edge in data.get("edges") or []:
        if not isinstance(edge, dict):
            continue
        if exclude_edge_id is not None and edge.get("id") == exclude_edge_id:
            continue
        u = str(edge.get("from") or "").strip()
        v = str(edge.get("to") or "").strip()
        if u and v:
            adj.setdefault(u, set()).add(v)

    visited: set[str] = {ENTRY_NODE_ID}
    queue: deque[str] = deque([ENTRY_NODE_ID])
    while queue:
        cur = queue.popleft()
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def _load_behaviors_index(behaviors_path: str | None) -> dict[str, dict[str, Any]]:
    if not behaviors_path or not os.path.isfile(behaviors_path):
        return {}
    data = load_json(behaviors_path)
    out: dict[str, dict[str, Any]] = {}
    for item in data.get("behaviors") or []:
        if isinstance(item, dict) and item.get("behavior_id"):
            out[str(item["behavior_id"])] = item
    return out


def validate_map_data(
    data: dict[str, Any],
    *,
    behaviors_index: dict[str, dict[str, Any]] | None = None,
    defects_list: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate `exploration_map.json` v2 invariants and single-root reachability from `entry`."""
    errors: list[str] = []
    version = data.get("schema_version")
    if version != MAP_SCHEMA_VERSION:
        errors.append(f"Expected schema_version={MAP_SCHEMA_VERSION}, got {version!r}.")

    entry_id = str(data.get("entry_node_id") or "").strip()
    if entry_id != ENTRY_NODE_ID:
        errors.append(f"Expected entry_node_id={ENTRY_NODE_ID!r}, got {entry_id!r}.")

    nodes_raw = data.get("nodes")
    if not isinstance(nodes_raw, list):
        errors.append("'nodes' must be a list.")
        nodes_raw = []

    node_ids: list[str] = []
    node_map: dict[str, dict[str, Any]] = {}
    screens: set[str] = set()
    has_entry = False

    for idx, node in enumerate(nodes_raw):
        if not isinstance(node, dict):
            errors.append(f"nodes[{idx}] must be an object.")
            continue
        raw_id = str(node.get("id") or "").strip()
        try:
            nid = validate_slug(raw_id, f"nodes[{idx}].id")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if nid in node_map:
            errors.append(f"Duplicate node id '{nid}' in nodes[].")
            continue

        kind = str(node.get("kind") or "").strip()
        if kind not in VALID_NODE_KINDS:
            errors.append(f"Node '{nid}' has invalid kind {kind!r}; expected one of {VALID_NODE_KINDS}.")
            continue

        if nid == ENTRY_NODE_ID or kind == "entry":
            if nid != ENTRY_NODE_ID or kind != "entry":
                errors.append(f"Virtual entry node must have id='{ENTRY_NODE_ID}' and kind='entry'.")
            for forbidden in ("screen", "environment", "dataset_id"):
                if node.get(forbidden) is not None:
                    errors.append(f"Virtual entry node '{ENTRY_NODE_ID}' must not set '{forbidden}'.")
            has_entry = True
        else:
            try:
                screen = validate_screen_id(node.get("screen"), f"nodes[{nid}].screen")
                screens.add(screen)
            except ValueError as exc:
                errors.append(f"Node '{nid}': {exc}")
            env = node.get("environment")
            if env is not None and not isinstance(env, dict):
                errors.append(f"Node '{nid}': 'environment' must be a JSON object.")
            ds = node.get("dataset_id")
            if ds is not None and not isinstance(ds, str):
                errors.append(f"Node '{nid}': 'dataset_id' must be a string or null.")

        node_ids.append(nid)
        node_map[nid] = node

    if not has_entry:
        errors.append(f"Missing permanent virtual entry node {{'id': '{ENTRY_NODE_ID}', 'kind': 'entry'}}.")

    edges_raw = data.get("edges")
    if not isinstance(edges_raw, list):
        errors.append("'edges' must be a list.")
        edges_raw = []

    edge_ids: set[str] = set()
    open_defects_by_edge: dict[str, list[str]] = {}
    for d in defects_list or []:
        if not isinstance(d, dict):
            continue
        if str(d.get("status") or "open").lower() != "open":
            continue
        did = str(d.get("defect_id") or "<unknown>")
        for eid in d.get("edge_ids") or []:
            open_defects_by_edge.setdefault(str(eid), []).append(did)

    beh_idx = behaviors_index or {}
    for idx, edge in enumerate(edges_raw):
        if not isinstance(edge, dict):
            errors.append(f"edges[{idx}] must be an object.")
            continue
        try:
            eid = validate_slug(str(edge.get("id") or ""), f"edges[{idx}].id")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if eid in edge_ids:
            errors.append(f"Duplicate edge id '{eid}' in edges[].")
            continue
        edge_ids.add(eid)

        kind = str(edge.get("kind") or "").strip()
        if kind not in VALID_EDGE_KINDS:
            errors.append(f"Edge '{eid}' has invalid kind {kind!r}; expected one of {VALID_EDGE_KINDS}.")
        status = str(edge.get("status") or "pending").strip()
        if status not in VALID_EDGE_STATUSES:
            errors.append(f"Edge '{eid}' has invalid status {status!r}; expected one of {VALID_EDGE_STATUSES}.")

        u = str(edge.get("from") or "").strip()
        v = str(edge.get("to") or "").strip()
        if u not in node_map:
            errors.append(f"Edge '{eid}' references unknown 'from' node '{u}'.")
        if v not in node_map:
            errors.append(f"Edge '{eid}' references unknown 'to' node '{v}'.")

        if kind == "launch":
            if u != ENTRY_NODE_ID:
                errors.append(f"Launch edge '{eid}' must start at '{ENTRY_NODE_ID}' (got '{u}').")
            if v == ENTRY_NODE_ID:
                errors.append(f"Launch edge '{eid}' cannot target '{ENTRY_NODE_ID}'.")
        else:
            if u == ENTRY_NODE_ID or v == ENTRY_NODE_ID:
                errors.append(f"Edge '{eid}' (kind='{kind}') cannot connect directly to virtual '{ENTRY_NODE_ID}'.")

        if kind == "environment_change":
            delta = edge.get("delta")
            if not isinstance(delta, dict) or not delta:
                errors.append(f"Edge '{eid}' (kind='environment_change') requires a non-empty 'delta' object.")
        if kind == "dataset_change":
            if not str(edge.get("dataset_id") or "").strip():
                errors.append(f"Edge '{eid}' (kind='dataset_change') requires a non-empty 'dataset_id'.")

        if status == "passed":
            if eid in open_defects_by_edge:
                errors.append(
                    f"Edge '{eid}' cannot have status='passed' while open defects reference it: {open_defects_by_edge[eid]}."
                )
            for bid in edge.get("behavior_ids") or []:
                b_obj = beh_idx.get(str(bid))
                if b_obj is not None and str(b_obj.get("status") or "pending") != "implemented":
                    errors.append(
                        f"Edge '{eid}' cannot have status='passed' while behavior '{bid}' has status='{b_obj.get('status')}'."
                    )

    reachable = reachable_from_entry(data) if has_entry else set()
    state_node_ids = [nid for nid in node_ids if nid != ENTRY_NODE_ID]
    unreachable_nodes = [nid for nid in state_node_ids if nid not in reachable]
    if unreachable_nodes:
        errors.append(f"Unreachable state nodes from '{ENTRY_NODE_ID}': {unreachable_nodes}.")

    dedup_errors = list(dict.fromkeys(errors))
    return {
        "valid": len(dedup_errors) == 0,
        "schema_version": version,
        "entry_node_id": ENTRY_NODE_ID,
        "node_count": len(state_node_ids),
        "screen_count": len(screens),
        "edge_count": len(edge_ids),
        "reachable_count": len(reachable - {ENTRY_NODE_ID}),
        "unreachable_nodes": unreachable_nodes,
        "errors": dedup_errors,
    }


def validate_map(
    map_path: str,
    *,
    behaviors_path: str | None = None,
    defects_path: str | None = None,
) -> dict[str, Any]:
    """Load and validate an `exploration_map.json` v2 file alongside sibling `behaviors.json` / `defects.json`."""
    session_dir = os.path.dirname(os.path.abspath(map_path))
    resolved_beh = behaviors_path or os.path.join(session_dir, "behaviors.json")
    resolved_def = defects_path or os.path.join(session_dir, "defects.json")
    beh_idx = _load_behaviors_index(resolved_beh)
    defects = load_defects(resolved_def) if os.path.isfile(resolved_def) else []
    return validate_map_data(load_map(map_path), behaviors_index=beh_idx, defects_list=defects)


# --- map/summary.py ---

def summarize_map(map_path: str) -> dict[str, Any]:
    """Compute node, screen, edge, and defect coverage summary for `exploration_map.json` v2."""
    data = load_map(map_path)
    diag = validate_map(map_path)

    nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict) and n.get("id") != ENTRY_NODE_ID]
    edges = [e for e in (data.get("edges") or []) if isinstance(e, dict)]

    screens = sorted({str(n.get("screen") or "") for n in nodes if n.get("screen")})
    edges_by_status = {k: 0 for k in VALID_EDGE_STATUSES}
    edges_by_kind = {k: 0 for k in VALID_EDGE_KINDS}
    next_pending_edge: str | None = None

    for edge in edges:
        st = str(edge.get("status") or "pending")
        kd = str(edge.get("kind") or "ui_action")
        edges_by_status[st] = edges_by_status.get(st, 0) + 1
        edges_by_kind[kd] = edges_by_kind.get(kd, 0) + 1
        if next_pending_edge is None and st in ("pending", "in_progress"):
            next_pending_edge = str(edge.get("id") or "")

    defects_path = os.path.join(os.path.dirname(os.path.abspath(map_path)), "defects.json")
    defect_summary = summarize_defects(defects_path) if os.path.isfile(defects_path) else None

    out: dict[str, Any] = {
        "schema_version": data.get("schema_version"),
        "entry_node_id": ENTRY_NODE_ID,
        "valid": diag["valid"],
        "validation_errors": diag["errors"],
        "unreachable_nodes": diag["unreachable_nodes"],
        "node_count": len(nodes),
        "screen_count": len(screens),
        "screens": screens,
        "edge_count": len(edges),
        "edges_by_status": edges_by_status,
        "edges_by_kind": edges_by_kind,
        "next_pending_edge": next_pending_edge,
    }
    if defect_summary is not None:
        out["defect_count"] = defect_summary["total"]
        out["defects_by_status"] = defect_summary["by_status"]
        out["defects_by_category"] = defect_summary["by_category"]
    return out
