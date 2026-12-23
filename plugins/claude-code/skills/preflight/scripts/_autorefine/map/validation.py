"""Single-root reachability and schema validation for `exploration_map.json` v2."""

from __future__ import annotations

from collections import deque
import os
from typing import Any

from _autorefine.common import load_json, validate_slug
from _autorefine.ledger import load_defects
from _autorefine.map.schema import (
    ENTRY_NODE_ID,
    MAP_SCHEMA_VERSION,
    VALID_EDGE_KINDS,
    VALID_EDGE_STATUSES,
    VALID_NODE_KINDS,
    load_map,
    validate_screen_id,
)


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
