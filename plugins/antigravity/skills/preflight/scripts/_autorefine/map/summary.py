"""Single-rooted exploration path graph summary statistics."""

from __future__ import annotations

from typing import Any

from _autorefine.map.pairs import summarize_pairs_in_map
from _autorefine.map.schema import (
    VALID_DEFECT_CATEGORIES,
    VALID_DEFECT_STATUSES,
    VALID_PATH_STATUSES,
    load_map,
)
from _autorefine.map.validation import validate_map_data


def summarize_map(map_path: str) -> dict[str, Any]:
    """Compute status, coverage, and single-root connectivity summary for `exploration_map.json`."""
    data = load_map(map_path)
    paths: list[dict[str, Any]] = data.get("paths", [])
    screens: list[dict[str, Any]] = data.get("screens", [])
    diag = validate_map_data(data)

    paths_by_status = {k: 0 for k in VALID_PATH_STATUSES}
    defects_by_status = {k: 0 for k in VALID_DEFECT_STATUSES}
    defects_by_category = {k: 0 for k in VALID_DEFECT_CATEGORIES}
    total_defects = 0
    priority_rank = {"P0": 0, "P1": 1, "P2": 2}
    pending_candidates: list[tuple[int, int, str]] = []

    for idx, p in enumerate(paths):
        st = str(p.get("status", "pending"))
        paths_by_status[st] = paths_by_status.get(st, 0) + 1
        if st in ("pending", "in_progress"):
            pending_candidates.append((priority_rank.get(str(p.get("priority", "P1")), 1), idx, str(p["path_id"])))
        for d in p.get("defects", []):
            total_defects += 1
            defects_by_status[str(d.get("status", "open"))] = defects_by_status.get(str(d.get("status", "open")), 0) + 1
            defects_by_category[str(d.get("category", "static"))] = (
                defects_by_category.get(str(d.get("category", "static")), 0) + 1
            )

    pending_candidates.sort()
    next_pending = pending_candidates[0][2] if pending_candidates else None

    rounds_list: list[dict[str, Any]] = data.get("rounds") if isinstance(data.get("rounds"), list) else []
    round_ids_seen = {
        str(r["round_id"]).strip() for r in rounds_list if isinstance(r, dict) and str(r.get("round_id") or "").strip()
    }
    refined_round_ids = {
        str(r["round_id"]).strip()
        for r in rounds_list
        if isinstance(r, dict)
        and str(r.get("round_id") or "").strip()
        and isinstance(r.get("defect_ids"), list)
        and len(r["defect_ids"]) > 0
    }
    for p in paths:
        for d in p.get("defects", []):
            drid = str(d.get("round_id") or "").strip()
            if drid:
                round_ids_seen.add(drid)
                refined_round_ids.add(drid)

    summary_out: dict[str, Any] = {
        "session_id": data.get("session_id", ""),
        "app_name": data.get("app_name", ""),
        "platform": data.get("platform", ""),
        "root_screen": diag["root_screen"],
        "valid": diag["valid"],
        "connected_components": diag["connected_components"],
        "unreachable_screens": diag["unreachable_screens"],
        "orphan_screens": diag["orphan_screens"],
        "direct_entry_paths": diag["direct_entry_paths"],
        "empty_step_paths": diag["empty_step_paths"],
        "validation_errors": diag["errors"],
        "screen_count": len(screens),
        "path_count": len(paths),
        "paths_by_status": paths_by_status,
        "defect_count": total_defects,
        "defects_by_status": defects_by_status,
        "defects_by_category": defects_by_category,
        "round_count": len(round_ids_seen),
        "rounds_refined": len(refined_round_ids),
        "next_pending_path": next_pending,
    }
    pair_cov = summarize_pairs_in_map(data)
    if pair_cov is not None:
        summary_out["pair_coverage"] = pair_cov
    if data.get("divergences"):
        summary_out["divergence_count"] = len(data["divergences"])
    return summary_out
