"""Single-root reachability, connected-component checks, and map schema validation."""

from __future__ import annotations

from collections import deque
from typing import Any

from _autorefine.map.pairs import validate_pairs_and_divergences_in_map
from _autorefine.map.schema import (
    check_path_passed_preconditions,
    load_map,
    normalize_and_validate_what_changed,
    normalize_round_status,
    validate_human_defect_text,
    validate_screen_id,
)


def reachable_from_root(
    data: dict[str, Any],
    root_screen: str,
    exclude_path_id: str | None = None,
    solid_only: bool = False,
) -> set[str]:
    """Compute forward-reachable screen IDs from `root_screen` across paths."""
    if not root_screen:
        return set()
    adj: dict[str, set[str]] = {}
    for p in data.get("paths") or []:
        if not isinstance(p, dict) or (exclude_path_id is not None and p.get("path_id") == exclude_path_id):
            continue
        entry = str(p.get("entry_screen") or "").strip()
        if not solid_only and p.get("direct_entry") and entry and entry != root_screen:
            adj.setdefault(root_screen, set()).add(entry)
        for st in p.get("steps") or []:
            if not isinstance(st, dict):
                continue
            u = str(st.get("from_screen") or "").strip()
            v = str(st.get("to_screen") or "").strip()
            if u and v:
                adj.setdefault(u, set()).add(v)

    visited: set[str] = {root_screen}
    queue: deque[str] = deque([root_screen])
    while queue:
        cur = queue.popleft()
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def compute_undirected_wcc(screen_ids: list[str], edges: list[tuple[str, str]]) -> int:
    """Count weakly connected components over `screen_ids` and `edges`."""
    if not screen_ids:
        return 0
    undir: dict[str, set[str]] = {sid: set() for sid in screen_ids}
    for u, v in edges:
        if u in undir and v in undir:
            undir[u].add(v)
            undir[v].add(u)
    seen: set[str] = set()
    count = 0
    for sid in screen_ids:
        if sid in seen:
            continue
        count += 1
        queue: deque[str] = deque([sid])
        seen.add(sid)
        while queue:
            cur = queue.popleft()
            for nxt in undir[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
    return count


def validate_map_data(data: dict[str, Any]) -> dict[str, Any]:
    """Validate single-root schema, slug hygiene, path step closure, and defect references."""
    errors: list[str] = []
    raw_root = str(data.get("root_screen") or "").strip()
    root_screen = ""
    if not raw_root:
        errors.append("Missing required top-level 'root_screen'.")
    else:
        try:
            root_screen = validate_screen_id(raw_root, "root_screen")
        except ValueError as exc:
            errors.append(str(exc))

    screens_raw = data.get("screens")
    if not isinstance(screens_raw, list):
        errors.append("'screens' must be a list.")
        screens_raw = []

    screen_ids: list[str] = []
    screen_set: set[str] = set()
    for idx, scr in enumerate(screens_raw):
        if not isinstance(scr, dict):
            errors.append(f"screens[{idx}] must be an object.")
            continue
        try:
            sid = validate_screen_id(str(scr.get("screen_id") or ""), f"screens[{idx}].screen_id")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        if sid in screen_set:
            errors.append(f"Duplicate screen_id '{sid}' in screens[].")
            continue
        screen_set.add(sid)
        screen_ids.append(sid)

    if root_screen and root_screen not in screen_set:
        errors.append(f"root_screen '{root_screen}' is not registered in screens[].")

    paths_raw = data.get("paths")
    if not isinstance(paths_raw, list):
        errors.append("'paths' must be a list.")
        paths_raw = []

    empty_step_paths: list[str] = []
    direct_entry_paths: list[str] = []
    referenced_screens: set[str] = set()
    all_directed_edges: list[tuple[str, str]] = []
    valid_path_entries: list[tuple[str, str, list[dict[str, Any]], bool, set[str]]] = []

    for p in paths_raw:
        if not isinstance(p, dict):
            errors.append("Every entry in paths[] must be an object.")
            continue
        pid = str(p.get("path_id") or "<unknown>")
        raw_entry = str(p.get("entry_screen") or "").strip()
        entry = ""
        if not raw_entry:
            errors.append(f"Path '{pid}' is missing entry_screen.")
        else:
            try:
                entry = validate_screen_id(raw_entry, f"paths[{pid}].entry_screen")
                if entry not in screen_set:
                    errors.append(f"Path '{pid}' entry_screen '{entry}' is not registered in screens[].")
                referenced_screens.add(entry)
            except ValueError as exc:
                errors.append(f"Path '{pid}': {exc}")

        is_direct = bool(p.get("direct_entry", False))
        if is_direct:
            if root_screen and entry == root_screen:
                errors.append(f"Path '{pid}' sets direct_entry=True while entry_screen equals root_screen '{root_screen}'.")
            else:
                direct_entry_paths.append(pid)
                if root_screen and entry:
                    all_directed_edges.append((root_screen, entry))

        steps = p.get("steps")
        if not isinstance(steps, list) or len(steps) == 0:
            empty_step_paths.append(pid)
            errors.append(f"Path '{pid}' must contain at least one step (empty steps are not allowed).")
            steps = []

        path_screens: set[str] = {entry} if entry else set()
        step_pairs: list[tuple[str, str]] = []
        for s_idx, st in enumerate(steps, start=1):
            if not isinstance(st, dict):
                errors.append(f"Path '{pid}' step {s_idx} must be an object.")
                continue
            try:
                u = validate_screen_id(str(st.get("from_screen") or ""), f"paths[{pid}].steps[{s_idx}].from_screen")
            except ValueError as exc:
                errors.append(f"Path '{pid}': {exc}")
                u = ""
            try:
                v = validate_screen_id(str(st.get("to_screen") or ""), f"paths[{pid}].steps[{s_idx}].to_screen")
            except ValueError as exc:
                errors.append(f"Path '{pid}': {exc}")
                v = ""
            if u and u not in screen_set:
                errors.append(f"Path '{pid}' step {s_idx} from_screen '{u}' is not registered in screens[].")
            if v and v not in screen_set:
                errors.append(f"Path '{pid}' step {s_idx} to_screen '{v}' is not registered in screens[].")
            if u and v:
                step_pairs.append((u, v))
                path_screens.update({u, v})
                referenced_screens.update({u, v})
                all_directed_edges.append((u, v))

        if steps and entry and step_pairs:
            first_from = str(steps[0].get("from_screen") or "").strip()
            if first_from and first_from != entry:
                errors.append(f"Path '{pid}' entry_screen '{entry}' must match steps[0].from_screen '{first_from}'.")

        raw_focus = str(p.get("focus_screen") or "").strip()
        if raw_focus:
            try:
                focus = validate_screen_id(raw_focus, f"paths[{pid}].focus_screen")
                if focus not in path_screens:
                    errors.append(
                        f"Path '{pid}' focus_screen '{focus}' must be one of the path's screens {sorted(path_screens)}."
                    )
            except ValueError as exc:
                errors.append(f"Path '{pid}': {exc}")

        for d in p.get("defects") or []:
            if not isinstance(d, dict):
                continue
            did = str(d.get("defect_id") or "<unknown>")
            raw_scene = str(d.get("scene_screen") or "").strip()
            if raw_scene:
                try:
                    sc = validate_screen_id(raw_scene, f"defects[{did}].scene_screen")
                    if sc not in screen_set:
                        errors.append(f"Defect '{did}' on path '{pid}' references unregistered scene_screen '{sc}'.")
                    elif sc not in path_screens:
                        errors.append(f"Defect '{did}' on path '{pid}' scene_screen '{sc}' is not traversed by path '{pid}'.")
                except ValueError as exc:
                    errors.append(f"Defect '{did}' on path '{pid}': {exc}")
            s_num = d.get("step_index")
            if s_num is not None and (not isinstance(s_num, int) or s_num < 1 or s_num > len(steps)):
                errors.append(
                    f"Defect '{did}' on path '{pid}' has out-of-range step_index={s_num!r} (expected 1..{len(steps)})."
                )
            for fname, fval in (
                (f"defects[{did}].title", d.get("title")),
                (f"defects[{did}].before.note", (d.get("before") or {}).get("note") if isinstance(d.get("before"), dict) else None),
                (f"defects[{did}].after.note", (d.get("after") or {}).get("note") if isinstance(d.get("after"), dict) else None),
            ):
                if isinstance(fval, str) and fval.strip():
                    try:
                        validate_human_defect_text(fval, fname)
                    except ValueError as exc:
                        errors.append(f"Defect '{did}' on path '{pid}': {exc}")
            raw_wc = d.get("what_changed")
            if raw_wc is not None:
                if not isinstance(raw_wc, list):
                    errors.append(f"Defect '{did}' on path '{pid}': what_changed must be a list of strings.")
                elif len(raw_wc) > 0:
                    try:
                        normalize_and_validate_what_changed(raw_wc)
                    except ValueError as exc:
                        errors.append(f"Defect '{did}' on path '{pid}': {exc}")
            if d.get("round_id") is not None and not isinstance(d.get("round_id"), str):
                errors.append(f"Defect '{did}' on path '{pid}': round_id must be a string when provided.")

        errors.extend(check_path_passed_preconditions(p))
        valid_path_entries.append((pid, entry, steps, is_direct, path_screens))

    known_path_ids = {pid for pid, _, _, _, _ in valid_path_entries if pid and pid != "<unknown>"}
    rounds_raw = data.get("rounds")
    if rounds_raw is not None:
        if not isinstance(rounds_raw, list):
            errors.append("'rounds' must be a list when provided.")
        else:
            seen_round_ids: set[str] = set()
            for r_idx, r_item in enumerate(rounds_raw):
                if not isinstance(r_item, dict):
                    errors.append(f"rounds[{r_idx}] must be an object.")
                    continue
                rid = str(r_item.get("round_id") or "").strip()
                if not rid:
                    errors.append(f"rounds[{r_idx}] is missing a non-empty 'round_id'.")
                elif rid in seen_round_ids:
                    errors.append(f"Duplicate round_id '{rid}' in rounds[].")
                else:
                    seen_round_ids.add(rid)
                raw_rst = r_item.get("status")
                if raw_rst is not None and str(raw_rst).strip():
                    try:
                        normalize_round_status(str(raw_rst))
                    except ValueError as exc:
                        errors.append(f"Round '{rid or r_idx}': {exc}")
                r_pid = str(r_item.get("path_id") or "").strip()
                if r_pid and r_pid not in known_path_ids:
                    errors.append(f"Round '{rid or r_idx}' references unknown path_id '{r_pid}'.")
                r_pids = r_item.get("path_ids")
                if r_pids is not None:
                    if not isinstance(r_pids, list):
                        errors.append(f"Round '{rid or r_idx}': path_ids must be a list of strings.")
                    else:
                        for item_pid in r_pids:
                            cp = str(item_pid or "").strip()
                            if cp and cp not in known_path_ids:
                                errors.append(f"Round '{rid or r_idx}' references unknown path_id '{cp}' in path_ids[].")

    reachable: set[str] = set()
    solid_reachable: set[str] = set()
    if root_screen and root_screen in screen_set:
        reachable = reachable_from_root(data, root_screen, solid_only=False)
        solid_reachable = reachable_from_root(data, root_screen, solid_only=True)
        for pid, entry, steps, is_direct, _ in valid_path_entries:
            if not steps or not entry:
                continue
            prior_reachable = reachable_from_root(data, root_screen, exclude_path_id=pid, solid_only=False)
            if entry != root_screen and not is_direct and entry not in prior_reachable:
                errors.append(
                    f"Path '{pid}' starts at '{entry}' which is not reachable from root_screen '{root_screen}'; "
                    "add connecting steps from a reachable screen or pass --direct-entry."
                )
            visited = set(prior_reachable) | {entry}
            for s_idx, st in enumerate(steps, start=1):
                if not isinstance(st, dict):
                    continue
                u = str(st.get("from_screen") or "").strip()
                v = str(st.get("to_screen") or "").strip()
                if u and u not in visited:
                    errors.append(
                        f"Path '{pid}' step {s_idx} starts at disconnected screen '{u}' "
                        "(not reachable from prior steps or root_screen)."
                    )
                if v:
                    visited.add(v)

    unreachable_screens = [sid for sid in screen_ids if sid not in reachable] if root_screen else list(screen_ids)
    orphan_screens = [
        sid for sid in screen_ids if sid not in referenced_screens and not (sid == root_screen and len(paths_raw) == 0)
    ]
    wcc = compute_undirected_wcc(screen_ids, all_directed_edges)

    if root_screen and unreachable_screens:
        errors.append(f"Unreachable screens from root_screen '{root_screen}': {unreachable_screens}.")
    if orphan_screens:
        errors.append(f"Orphan screens not traversed by any path: {orphan_screens}.")
    if screen_ids and wcc != 1:
        errors.append(f"Expected 1 connected component rooted at '{root_screen}', found {wcc}.")

    errors.extend(validate_pairs_and_divergences_in_map(data))

    dedup_errors = list(dict.fromkeys(errors))
    return {
        "valid": len(dedup_errors) == 0,
        "root_screen": root_screen or None,
        "screen_count": len(screen_ids),
        "path_count": len(paths_raw),
        "connected_components": wcc,
        "reachable_count": len(reachable),
        "solid_reachable_count": len(solid_reachable),
        "unreachable_screens": unreachable_screens,
        "orphan_screens": orphan_screens,
        "direct_entry_paths": direct_entry_paths,
        "empty_step_paths": empty_step_paths,
        "errors": dedup_errors,
    }


def validate_map(map_path: str) -> dict[str, Any]:
    """Load and validate an exploration_map.json file."""
    return validate_map_data(load_map(map_path))
