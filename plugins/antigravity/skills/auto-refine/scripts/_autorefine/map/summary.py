"""Summary statistics for `exploration_map.json` v2 single-root state graphs."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.ledger import summarize_defects
from _autorefine.map.schema import ENTRY_NODE_ID, VALID_EDGE_KINDS, VALID_EDGE_STATUSES, load_map
from _autorefine.map.validation import validate_map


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
