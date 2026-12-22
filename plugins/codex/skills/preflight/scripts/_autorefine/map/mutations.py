"""Exploration map structural mutations (init, screens, root switching, and path upserts)."""

from __future__ import annotations

import json
import os
from typing import Any

from _autorefine.common import utc_now_iso
from _autorefine.map.pairs import normalize_interaction_pair, validate_pairs_and_divergences_in_map
from _autorefine.map.schema import (
    MAP_VERSION,
    VALID_PATH_STATUSES,
    VALID_PRIORITIES,
    ensure_screen,
    find_path,
    load_map,
    path_traversed_screens,
    save_map,
    validate_path_status_transition,
    validate_screen_id,
)
from _autorefine.map.validation import reachable_from_root, validate_map_data


def _merge_carried_divergences_into_map(map_path: str, payload: dict[str, Any]) -> str | None:
    """Import `<map_dir>/carried_divergences.json` produced by `sync-diff` when present."""
    staged_path = os.path.join(os.path.dirname(os.path.abspath(map_path)), "carried_divergences.json")
    if not os.path.isfile(staged_path):
        return None
    try:
        with open(staged_path, "r", encoding="utf-8") as fh:
            staged = json.load(fh)
    except (OSError, ValueError):
        return None
    incoming = [d for d in (staged.get("divergences") or []) if isinstance(d, dict) and d.get("divergence_id")]
    if incoming:
        existing = {
            str(d["divergence_id"]): d
            for d in (payload.get("divergences") or [])
            if isinstance(d, dict) and d.get("divergence_id")
        }
        for div in incoming:
            existing.setdefault(str(div["divergence_id"]), div)
        payload["divergences"] = list(existing.values())
    return staged_path


def init_exploration_map(
    map_path: str,
    session_id: str,
    app_name: str,
    platform: str,
    root_screen: str,
    root_title: str | None = None,
    discovery_sources: list[str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Initialize `<session_dir>/exploration_map.json` (idempotent unless `force=True`)."""
    root_sid = validate_screen_id(root_screen, "root_screen")
    now = utc_now_iso()
    sources = [s.strip() for s in (discovery_sources or []) if s.strip()] or [
        "accessibility_tree",
        "design_spec",
        "source_code",
    ]

    if os.path.isfile(map_path) and not force:
        payload = load_map(map_path)
        payload["session_id"] = session_id or payload.get("session_id") or ""
        payload["app_name"] = app_name or payload.get("app_name") or ""
        payload["platform"] = platform or payload.get("platform") or ""
        if not payload.get("root_screen"):
            payload["root_screen"] = root_sid
        ensure_screen(payload, str(payload["root_screen"]), title=root_title)
        consumed_stage = _merge_carried_divergences_into_map(map_path, payload)
        save_map(map_path, payload)
        if consumed_stage:
            try:
                os.unlink(consumed_stage)
            except OSError:
                pass
        return payload

    payload = {
        "version": MAP_VERSION,
        "session_id": session_id,
        "app_name": app_name,
        "platform": platform,
        "root_screen": root_sid,
        "created_at": now,
        "updated_at": now,
        "discovery_sources": sources,
        "screens": [],
        "paths": [],
        "rounds": [],
    }
    ensure_screen(payload, root_sid, title=root_title)
    consumed_stage = _merge_carried_divergences_into_map(map_path, payload)
    save_map(map_path, payload)
    if consumed_stage:
        try:
            os.unlink(consumed_stage)
        except OSError:
            pass
    return payload


def upsert_screen(
    map_path: str,
    screen_id: str,
    title: str,
    description: str = "",
    accessibility_summary: str = "",
    sample_frame: str | None = None,
) -> dict[str, Any]:
    """Create or update a canonical screen node in `exploration_map.json`."""
    data = load_map(map_path)
    scr = ensure_screen(data, screen_id, title=title)
    if title.strip():
        scr["title"] = title.strip()
    if description:
        scr["description"] = description
    if accessibility_summary:
        scr["accessibility_summary"] = accessibility_summary
    if sample_frame is not None:
        scr["sample_frame"] = sample_frame
    save_map(map_path, data)
    return scr


def set_root_screen(
    map_path: str,
    root_screen: str,
    title: str | None = None,
    auto_direct_entry_prev_root: bool = False,
) -> dict[str, Any]:
    """Switch `root_screen` while guaranteeing all existing paths stay connected."""
    data = load_map(map_path)
    new_root = validate_screen_id(root_screen, "root_screen")
    old_root = str(data.get("root_screen") or "").strip()

    candidate = json.loads(json.dumps(data))
    ensure_screen(candidate, new_root, title=title)
    if title and title.strip():
        ensure_screen(candidate, new_root)["title"] = title.strip()
    candidate["root_screen"] = new_root

    for p in candidate.get("paths") or []:
        if not isinstance(p, dict):
            continue
        entry = str(p.get("entry_screen") or "").strip()
        if entry == new_root:
            p["direct_entry"] = False
        elif auto_direct_entry_prev_root and old_root and entry == old_root:
            p["direct_entry"] = True

    diag = validate_map_data(candidate)
    if not diag["valid"]:
        raise ValueError(
            f"Cannot switch root_screen to '{new_root}' without breaking connectivity: " + "; ".join(diag["errors"])
        )
    save_map(map_path, candidate)
    return diag


def delete_screen(map_path: str, screen_id: str) -> dict[str, Any]:
    """Remove an unreferenced non-root canonical screen from `exploration_map.json`."""
    data = load_map(map_path)
    sid = validate_screen_id(screen_id, "screen_id")
    if sid == str(data.get("root_screen") or "").strip():
        raise ValueError(f"Cannot delete root_screen '{sid}'.")

    screens = data.get("screens") or []
    if not any(isinstance(s, dict) and s.get("screen_id") == sid for s in screens):
        raise KeyError(f"Screen not found: {sid}")

    for p in data.get("paths") or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("path_id") or "")
        if sid in path_traversed_screens(p) or str(p.get("focus_screen") or "") == sid:
            raise ValueError(f"Cannot delete screen '{sid}'; still referenced by path '{pid}'.")
        for d in p.get("defects") or []:
            if isinstance(d, dict) and str(d.get("scene_screen") or "") == sid:
                raise ValueError(
                    f"Cannot delete screen '{sid}'; still referenced by defect '{d.get('defect_id')}' on path '{pid}'."
                )

    data["screens"] = [s for s in screens if not (isinstance(s, dict) and s.get("screen_id") == sid)]
    save_map(map_path, data)
    return {"deleted_screen": sid, "remaining_screens": len(data["screens"])}


def delete_path(map_path: str, path_id: str, prune_orphan_screens: bool = False) -> dict[str, Any]:
    """Delete an exploration path without stranding downstream non-direct-entry paths."""
    data = load_map(map_path)
    paths = data.get("paths") or []
    idx_to_remove = next(
        (idx for idx, p in enumerate(paths) if isinstance(p, dict) and p.get("path_id") == path_id),
        None,
    )
    if idx_to_remove is None:
        raise KeyError(f"Exploration path not found: {path_id}")

    candidate = json.loads(json.dumps(data))
    del candidate["paths"][idx_to_remove]
    for r_item in candidate.get("rounds") or []:
        if not isinstance(r_item, dict):
            continue
        if r_item.get("path_id") == path_id:
            r_item["path_id"] = ""
        if isinstance(r_item.get("path_ids"), list):
            r_item["path_ids"] = [p for p in r_item["path_ids"] if p != path_id]
            if not r_item.get("path_id") and r_item["path_ids"]:
                r_item["path_id"] = r_item["path_ids"][0]

    if prune_orphan_screens:
        root_screen = str(candidate.get("root_screen") or "").strip()
        keep_ids: set[str] = {root_screen} if root_screen else set()
        for p in candidate["paths"]:
            keep_ids |= path_traversed_screens(p)
            if str(p.get("focus_screen") or "").strip():
                keep_ids.add(str(p["focus_screen"]).strip())
            for d in p.get("defects") or []:
                if str(d.get("scene_screen") or "").strip():
                    keep_ids.add(str(d["scene_screen"]).strip())
        candidate["screens"] = [
            s for s in (candidate.get("screens") or []) if isinstance(s, dict) and s.get("screen_id") in keep_ids
        ]

    diag = validate_map_data(candidate)
    if not diag["valid"]:
        raise ValueError(f"Cannot delete path '{path_id}': " + "; ".join(diag["errors"]))
    save_map(map_path, candidate)
    return {
        "deleted_path": path_id,
        "remaining_paths": len(candidate["paths"]),
        "remaining_screens": len(candidate["screens"]),
    }


def _resolve_default_focus_screen(steps: list[dict[str, Any]], entry_screen: str) -> str:
    for st in reversed(steps):
        to_sid = str(st.get("to_screen") or "").strip()
        if to_sid and to_sid != entry_screen:
            return to_sid
    if steps and str(steps[-1].get("to_screen") or "").strip():
        return str(steps[-1]["to_screen"]).strip()
    return entry_screen


def _normalize_steps(raw_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"Step {idx} must be a JSON object.")
        step: dict[str, Any] = {
            "step_index": idx,
            "from_screen": validate_screen_id(raw.get("from_screen"), f"steps[{idx}].from_screen"),
            "to_screen": validate_screen_id(raw.get("to_screen"), f"steps[{idx}].to_screen"),
            "action": str(raw.get("action") or "").strip(),
            "accessibility_target": str(raw.get("accessibility_target") or "").strip(),
            "expected_outcome": str(raw.get("expected_outcome") or "").strip(),
        }
        if raw.get("reference_scenario"):
            step["reference_scenario"] = str(raw["reference_scenario"]).strip()
        if raw.get("interaction_pair") is not None:
            step["interaction_pair"] = normalize_interaction_pair(
                raw["interaction_pair"], f"steps[{idx}].interaction_pair"
            )
        normalized.append(step)
    return normalized


def _normalize_tags(raw_tags: list[str] | str | None) -> list[str] | None:
    if raw_tags is None:
        return None
    items = [t.strip() for t in raw_tags.split(",")] if isinstance(raw_tags, str) else [str(t).strip() for t in raw_tags]
    return list(dict.fromkeys(t for t in items if t))


def upsert_path(
    map_path: str,
    path_id: str,
    title: str,
    priority: str = "P1",
    status: str = "pending",
    entry_screen: str = "",
    discovery_source: str = "accessibility_tree",
    steps: list[dict[str, Any]] | None = None,
    direct_entry: bool | None = None,
    focus_screen: str | None = None,
    conditions: dict[str, Any] | None = None,
    tags: list[str] | str | None = None,
) -> dict[str, Any]:
    """Create or update an exploration path while enforcing strict single-root connectivity."""
    if priority not in VALID_PRIORITIES:
        raise ValueError(f"Invalid priority '{priority}'; expected one of {VALID_PRIORITIES}")
    if status not in VALID_PATH_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_PATH_STATUSES}")

    data = load_map(map_path)
    root_screen = validate_screen_id(str(data.get("root_screen") or ""), "root_screen")
    existing = next((item for item in data.setdefault("paths", []) if item.get("path_id") == path_id), None)

    effective_steps = (
        _normalize_steps(steps)
        if steps is not None
        else (_normalize_steps(list(existing.get("steps") or [])) if existing is not None else [])
    )
    if not effective_steps:
        raise ValueError(
            f"Path '{path_id}' must include at least one step in `steps` "
            "(for root-only checks, add a self-step from root_screen to root_screen)."
        )

    first_from = effective_steps[0]["from_screen"]
    resolved_entry = validate_screen_id(entry_screen.strip(), "entry_screen") if entry_screen.strip() else first_from
    if resolved_entry != first_from:
        raise ValueError(
            f"Path '{path_id}' entry_screen '{resolved_entry}' must match steps[0].from_screen '{first_from}'."
        )

    resolved_direct = (
        bool(direct_entry)
        if direct_entry is not None
        else (bool(existing.get("direct_entry", False)) if existing is not None else False)
    )
    if resolved_entry == root_screen:
        resolved_direct = False

    prior_reachable = reachable_from_root(data, root_screen, exclude_path_id=path_id, solid_only=False)
    if resolved_entry != root_screen and not resolved_direct and resolved_entry not in prior_reachable:
        raise ValueError(
            f"Path '{path_id}' entry_screen '{resolved_entry}' is not reachable from root_screen '{root_screen}'. "
            "Start from a reachable screen, add bridging steps, or pass direct_entry=True (--direct-entry)."
        )

    visited = set(prior_reachable) | {resolved_entry}
    path_screens: set[str] = {resolved_entry}
    for step in effective_steps:
        if step["from_screen"] not in visited:
            raise ValueError(
                f"Path '{path_id}' step {step['step_index']} starts at disconnected screen '{step['from_screen']}'."
            )
        visited.add(step["to_screen"])
        path_screens.update({step["from_screen"], step["to_screen"]})

    if focus_screen is not None:
        if focus_screen.strip():
            resolved_focus = validate_screen_id(focus_screen.strip(), "focus_screen")
            if resolved_focus not in path_screens:
                raise ValueError(
                    f"Path '{path_id}' focus_screen '{resolved_focus}' must belong to path screens {sorted(path_screens)}."
                )
        else:
            resolved_focus = _resolve_default_focus_screen(effective_steps, resolved_entry)
    elif existing is not None and str(existing.get("focus_screen") or "").strip() in path_screens:
        resolved_focus = str(existing["focus_screen"]).strip()
    else:
        resolved_focus = _resolve_default_focus_screen(effective_steps, resolved_entry)

    if existing is not None and steps is not None:
        for d in existing.get("defects") or []:
            if not isinstance(d, dict):
                continue
            did = str(d.get("defect_id") or "")
            sc = str(d.get("scene_screen") or "").strip()
            if sc and sc not in path_screens:
                raise ValueError(f"Updating steps on path '{path_id}' would orphan defect '{did}' scene_screen '{sc}'.")
            si = d.get("step_index")
            if si is not None and (not isinstance(si, int) or si < 1 or si > len(effective_steps)):
                raise ValueError(f"Updating steps on path '{path_id}' would invalidate defect '{did}' step_index={si}.")

    candidate = json.loads(json.dumps(data))
    ensure_screen(candidate, resolved_entry)
    for step in effective_steps:
        ensure_screen(candidate, step["from_screen"])
        ensure_screen(candidate, step["to_screen"])

    norm_tags = _normalize_tags(tags)
    cand_paths: list[dict[str, Any]] = candidate.setdefault("paths", [])
    cand_existing = next((item for item in cand_paths if item.get("path_id") == path_id), None)

    if cand_existing is None:
        entry: dict[str, Any] = {
            "path_id": path_id,
            "title": title,
            "priority": priority,
            "status": status,
            "entry_screen": resolved_entry,
            "focus_screen": resolved_focus,
            "direct_entry": resolved_direct,
            "discovery_source": discovery_source,
            "conditions": dict(conditions or {}),
            "tags": list(norm_tags or []),
            "steps": effective_steps,
            "baseline": None,
            "final": None,
            "defects": [],
        }
        cand_paths.append(entry)
    else:
        if title:
            cand_existing["title"] = title
        cand_existing.update(
            {
                "priority": priority,
                "status": status,
                "entry_screen": resolved_entry,
                "focus_screen": resolved_focus,
                "direct_entry": resolved_direct,
                "steps": effective_steps,
            }
        )
        if discovery_source:
            cand_existing["discovery_source"] = discovery_source
        if conditions is not None:
            cand_existing["conditions"] = dict(conditions)
        else:
            cand_existing.setdefault("conditions", {})
        if norm_tags is not None:
            cand_existing["tags"] = norm_tags
        else:
            cand_existing.setdefault("tags", [])
        entry = cand_existing

    wired_pair_ids = {
        str(st["interaction_pair"]["pair_id"])
        for st in effective_steps
        if isinstance(st.get("interaction_pair"), dict) and st["interaction_pair"].get("pair_id")
    }
    if wired_pair_ids and isinstance(candidate.get("unmatched_interactions"), list):
        candidate["unmatched_interactions"] = [
            u
            for u in candidate["unmatched_interactions"]
            if not (isinstance(u, dict) and str(u.get("pair_id") or "") in wired_pair_ids)
        ]

    pair_errors = validate_pairs_and_divergences_in_map(candidate)
    if pair_errors:
        raise ValueError("; ".join(pair_errors))

    reachable_after = reachable_from_root(candidate, root_screen, solid_only=False)
    for other in cand_paths:
        if other.get("path_id") == path_id:
            continue
        other_entry = str(other.get("entry_screen") or "").strip()
        if other_entry and other_entry != root_screen and not other.get("direct_entry") and other_entry not in reachable_after:
            raise ValueError(
                f"Updating path '{path_id}' would strand downstream path '{other.get('path_id')}' "
                f"(entry_screen '{other_entry}' becomes unreachable from root_screen '{root_screen}')."
            )

    validate_path_status_transition(entry)
    save_map(map_path, candidate)
    return entry


def set_path_status(map_path: str, path_id: str, status: str) -> dict[str, Any]:
    """Update the status of an exploration path after verifying precondition guards."""
    if status not in VALID_PATH_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_PATH_STATUSES}")
    data = load_map(map_path)
    path_entry = find_path(data, path_id)
    path_entry["status"] = status
    validate_path_status_transition(path_entry)
    save_map(map_path, data)
    return path_entry
