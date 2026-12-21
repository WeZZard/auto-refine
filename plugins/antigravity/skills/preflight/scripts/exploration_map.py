#!/usr/bin/env python3
"""
Exploration path map and Before/After evidence ledger for auto-refine sessions.

Maintains `<session_dir>/exploration_map.json` with a single declared
`root_screen`, canonical screen nodes, exploration paths with optional test
conditions and `focus_screen`, per-path baseline/final snapshots, and
per-defect before/after static and motion evidence.
"""

from __future__ import annotations

import argparse
from collections import deque
import datetime as dt
import importlib
import json
import os
import re
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_interaction_pairs() -> Any:
    if SCRIPT_DIR not in sys.path:
        sys.path.insert(0, SCRIPT_DIR)
    return importlib.import_module("interaction_pairs")

MAP_VERSION = 1
VALID_PRIORITIES = ("P0", "P1", "P2")
VALID_PATH_STATUSES = ("pending", "in_progress", "passed", "deferred", "skipped")
VALID_DEFECT_CATEGORIES = ("static", "motion")
VALID_DEFECT_SEVERITIES = ("high", "medium", "low")
VALID_DEFECT_STATUSES = ("open", "fixed", "deferred")
VALID_ROUND_STATUSES = ("pass", "passed", "in_progress", "fail", "failed", "deferred")
VALID_ANNOTATION_SIDES = ("both", "before", "after")
VALID_ANNOTATION_SOURCES = ("audit", "diff")
SCREEN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
DEFECT_COPY_NOISE_RE = re.compile(
    r"(?:\bVerified\s+PASS\b|\brun-\d+\b|\bframe_\d+(?:\.png)?\b|"
    r"\bUICTContentSizeCategory\w*\b|\bAccessibility(?:XXXL|XXL|XL|L|M)\b)",
    re.IGNORECASE,
)
WHAT_CHANGED_CONDITION_FIRST_RE = re.compile(
    r"^(?:at|when|while|if|during|previously|before|"
    r"in\s+(?:landscape\w*|portrait\w*|dark|light|compact|regular)|"
    r"under\s+\w+|on\s+(?:ios|ipados|macos|iphone|ipad))\b",
    re.IGNORECASE,
)
WHAT_CHANGED_SENTENCE_END_RE = re.compile(r"""[.!?\u3002\uff01\uff1f]["')\]}]*$""")
WHAT_CHANGED_BULLET_PREFIX_RE = re.compile(r"^(?:[-*\u2022]|\d+[.)])\s+")


def validate_human_defect_text(text: str, field_name: str) -> str:
    """Reject internal test-runner log tokens and raw Dynamic Type enum suffixes in human-facing defect copy."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return cleaned
    match = DEFECT_COPY_NOISE_RE.search(cleaned)
    if match:
        raise ValueError(
            f"Invalid {field_name}: forbidden log or raw enum token {match.group(0)!r}. "
            "Use plain human-readable UI terminology (for example, 'Accessibility Large' instead of "
            "'AccessibilityL') and keep run/frame references or source symbols in --fix-summary or playtest-ledger.md."
        )
    return cleaned


def normalize_and_validate_what_changed(items: Any) -> list[str]:
    """Normalize and validate Change-First, complete-sentence what_changed bullets."""
    if not isinstance(items, list) or len(items) == 0:
        raise ValueError("what_changed must be a non-empty list of 1 to 8 concise complete-sentence bullets.")
    if len(items) > 8:
        raise ValueError(f"what_changed accepts at most 8 bullets (got {len(items)}).")
    cleaned: list[str] = []
    for idx, raw in enumerate(items, start=1):
        if not isinstance(raw, str):
            raise ValueError(f"what_changed[{idx}] must be a string.")
        bullet = WHAT_CHANGED_BULLET_PREFIX_RE.sub("", raw.strip()).strip()
        if not bullet:
            raise ValueError(f"what_changed[{idx}] cannot be empty.")
        validate_human_defect_text(bullet, f"what_changed[{idx}]")
        if not WHAT_CHANGED_SENTENCE_END_RE.search(bullet):
            raise ValueError(
                f"Invalid what_changed[{idx}] {bullet!r}: every bullet must be a grammatically complete "
                "sentence ending with terminal punctuation ('.', '!', or '?')."
            )
        if WHAT_CHANGED_CONDITION_FIRST_RE.match(bullet):
            raise ValueError(
                f"Invalid what_changed[{idx}] {bullet!r}: follow Change-First, Condition-After order by "
                "starting with the UI element and concrete visual change, and placing triggering conditions "
                "('at ...', 'when ...', 'in ...') after the change."
            )
        cleaned.append(bullet)
    return cleaned


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_map(path: str) -> dict[str, Any]:
    """Load an exploration_map.json file from disk."""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_map(path: str, payload: dict[str, Any]) -> None:
    """Atomically write an exploration_map.json payload to disk."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload["updated_at"] = utc_now_iso()
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


def validate_screen_id(raw: str | None, field_name: str = "screen_id") -> str:
    """Validate and return a canonical lowercase ASCII screen slug."""
    sid = str(raw or "").strip()
    if not sid or not SCREEN_ID_RE.match(sid):
        raise ValueError(
            f"Invalid {field_name} {raw!r}; expected canonical lowercase slug matching ^[a-z][a-z0-9_-]*$ "
            "(no spaces, parentheses, arrows, or slashes)."
        )
    return sid


def _default_screen_title(screen_id: str) -> str:
    return screen_id.replace("-", " ").replace("_", " ").title()


def _ensure_screen(
    data: dict[str, Any],
    screen_id: str,
    title: str | None = None,
) -> dict[str, Any]:
    """Return an existing canonical screen entry or create a minimal validated node."""
    sid = validate_screen_id(screen_id, "screen_id")
    screens: list[dict[str, Any]] = data.setdefault("screens", [])
    for scr in screens:
        if scr.get("screen_id") == sid:
            return scr
    created = {
        "screen_id": sid,
        "title": title.strip() if title and title.strip() else _default_screen_title(sid),
        "description": "",
        "accessibility_summary": "",
        "sample_frame": None,
    }
    screens.append(created)
    return created


def _find_path(data: dict[str, Any], path_id: str) -> dict[str, Any]:
    """Locate an exploration path by path_id or raise KeyError."""
    for item in data.get("paths", []):
        if item.get("path_id") == path_id:
            return item
    raise KeyError(f"Exploration path not found: {path_id}")


def _path_traversed_screens(path_entry: dict[str, Any]) -> set[str]:
    """Return all canonical screen IDs referenced in a path's entry or steps."""
    screens: set[str] = set()
    entry = str(path_entry.get("entry_screen") or "").strip()
    if entry:
        screens.add(entry)
    for st in path_entry.get("steps") or []:
        if not isinstance(st, dict):
            continue
        u = str(st.get("from_screen") or "").strip()
        v = str(st.get("to_screen") or "").strip()
        if u:
            screens.add(u)
        if v:
            screens.add(v)
    return screens


def _resolve_default_focus_screen(steps: list[dict[str, Any]], entry_screen: str) -> str:
    """Infer default focus_screen from the path's primary destination or last step."""
    for st in reversed(steps):
        to_sid = str(st.get("to_screen") or "").strip()
        if to_sid and to_sid != entry_screen:
            return to_sid
    if steps:
        last_to = str(steps[-1].get("to_screen") or "").strip()
        if last_to:
            return last_to
    return entry_screen


def _reachable_from_root(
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
        if not isinstance(p, dict):
            continue
        if exclude_path_id is not None and p.get("path_id") == exclude_path_id:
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
    q: deque[str] = deque([root_screen])
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)
    return visited


def _compute_undirected_wcc(screen_ids: list[str], edges: list[tuple[str, str]]) -> int:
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
        q: deque[str] = deque([sid])
        seen.add(sid)
        while q:
            cur = q.popleft()
            for nxt in undir[cur]:
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
    return count


def _normalize_round_status(raw: str | None, default: str = "passed") -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return default
    if cleaned not in VALID_ROUND_STATUSES:
        raise ValueError(
            f"Invalid round status {raw!r}; expected one of {VALID_ROUND_STATUSES}"
        )
    return cleaned


def _infer_round_index(round_id: str, existing_rounds: list[dict[str, Any]]) -> int:
    m = re.search(r"([1-9][0-9]*)$", round_id.strip())
    if m:
        return int(m.group(1))
    m_any = re.search(r"0*([1-9][0-9]*)", round_id.strip())
    if m_any:
        return int(m_any.group(1))
    max_existing = max(
        (int(r.get("round_index") or 0) for r in existing_rounds if isinstance(r, dict)),
        default=0,
    )
    return max_existing + 1


def _upsert_round_in_data(
    data: dict[str, Any],
    round_id: str,
    *,
    round_index: int | None = None,
    wave: int | None = None,
    path_id: str | None = None,
    path_ids: list[str] | None = None,
    status: str | None = None,
    duration_sec: float | None = None,
    run_dir: str | None = None,
    defect_ids: list[str] | None = None,
    notes: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    rid = str(round_id or "").strip()
    if not rid:
        raise ValueError("round_id must be a non-empty string.")
    if wave is not None and (not isinstance(wave, int) or wave <= 0):
        raise ValueError(f"wave must be a positive integer (got {wave!r}).")

    known_paths = {
        str(p.get("path_id") or "")
        for p in (data.get("paths") or [])
        if isinstance(p, dict) and p.get("path_id")
    }
    explicit_primary = path_id.strip() if (path_id is not None and path_id.strip()) else ""
    incoming_pids: list[str] = []
    for pid in path_ids or []:
        cleaned_pid = str(pid or "").strip()
        if cleaned_pid and cleaned_pid not in incoming_pids:
            incoming_pids.append(cleaned_pid)
    if explicit_primary and explicit_primary not in incoming_pids:
        incoming_pids.append(explicit_primary)
    for pid in incoming_pids:
        if pid not in known_paths:
            raise KeyError(f"Exploration path not found for round '{rid}': {pid}")

    rounds: list[dict[str, Any]] = data.setdefault("rounds", [])
    existing: dict[str, Any] | None = None
    for item in rounds:
        if isinstance(item, dict) and item.get("round_id") == rid:
            existing = item
            break

    now = recorded_at.strip() if (isinstance(recorded_at, str) and recorded_at.strip()) else utc_now_iso()
    if existing is None:
        resolved_index = (
            int(round_index)
            if (round_index is not None and int(round_index) > 0)
            else _infer_round_index(rid, rounds)
        )
        norm_defects = [str(d).strip() for d in (defect_ids or []) if str(d).strip()]
        created: dict[str, Any] = {
            "round_id": rid,
            "round_index": resolved_index,
            "wave": wave,
            "path_id": explicit_primary or (incoming_pids[0] if incoming_pids else ""),
            "path_ids": list(incoming_pids),
            "status": _normalize_round_status(status, default="passed"),
            "duration_sec": float(duration_sec) if duration_sec is not None else None,
            "run_dir": str(run_dir or "").strip(),
            "defect_ids": norm_defects,
            "notes": str(notes or "").strip(),
            "recorded_at": now,
        }
        rounds.append(created)
        return created

    if round_index is not None and int(round_index) > 0:
        existing["round_index"] = int(round_index)
    elif not existing.get("round_index"):
        existing["round_index"] = _infer_round_index(rid, rounds)
    if wave is not None:
        existing["wave"] = wave
    if incoming_pids:
        merged_pids = list(existing.get("path_ids") or [])
        if existing.get("path_id") and existing["path_id"] not in merged_pids:
            merged_pids.insert(0, str(existing["path_id"]))
        for pid in incoming_pids:
            if pid not in merged_pids:
                merged_pids.append(pid)
        existing["path_ids"] = merged_pids
        if path_id is not None and path_id.strip():
            existing["path_id"] = path_id.strip()
        elif not existing.get("path_id"):
            existing["path_id"] = merged_pids[0]
    if status is not None:
        existing["status"] = _normalize_round_status(status)
    if duration_sec is not None:
        existing["duration_sec"] = float(duration_sec)
    if run_dir is not None and run_dir.strip():
        existing["run_dir"] = run_dir.strip()
    if defect_ids is not None:
        merged_dids = list(existing.get("defect_ids") or [])
        for did in defect_ids:
            cleaned_did = str(did or "").strip()
            if cleaned_did and cleaned_did not in merged_dids:
                merged_dids.append(cleaned_did)
        existing["defect_ids"] = merged_dids
    if notes is not None and notes.strip():
        existing["notes"] = notes.strip()
    if recorded_at is not None and recorded_at.strip():
        existing["recorded_at"] = recorded_at.strip()
    elif not existing.get("recorded_at"):
        existing["recorded_at"] = now
    return existing


def upsert_round(
    map_path: str,
    round_id: str,
    round_index: int | None = None,
    wave: int | None = None,
    path_id: str | None = None,
    path_ids: list[str] | None = None,
    status: str | None = None,
    duration_sec: float | None = None,
    run_dir: str | None = None,
    defect_ids: list[str] | None = None,
    notes: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    """Create or update a refinement round entry inside `exploration_map.json`."""
    data = load_map(map_path)
    entry = _upsert_round_in_data(
        data,
        round_id,
        round_index=round_index,
        wave=wave,
        path_id=path_id,
        path_ids=path_ids,
        status=status,
        duration_sec=duration_sec,
        run_dir=run_dir,
        defect_ids=defect_ids,
        notes=notes,
        recorded_at=recorded_at,
    )
    save_map(map_path, data)
    return entry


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
        raw_sid = str(scr.get("screen_id") or "")
        try:
            sid = validate_screen_id(raw_sid, f"screens[{idx}].screen_id")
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
    solid_edges: list[tuple[str, str]] = []

    # First pass: collect edges and structural checks per path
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
                path_screens.add(u)
                path_screens.add(v)
                referenced_screens.add(u)
                referenced_screens.add(v)
                solid_edges.append((u, v))
                all_directed_edges.append((u, v))

        if steps and entry and step_pairs:
            first_from = str(steps[0].get("from_screen") or "").strip()
            if first_from and first_from != entry:
                errors.append(
                    f"Path '{pid}' entry_screen '{entry}' must match steps[0].from_screen '{first_from}'."
                )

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
                        errors.append(
                            f"Defect '{did}' on path '{pid}' scene_screen '{sc}' is not traversed by path '{pid}'."
                        )
                except ValueError as exc:
                    errors.append(f"Defect '{did}' on path '{pid}': {exc}")
            s_num = d.get("step_index")
            if s_num is not None:
                if not isinstance(s_num, int) or s_num < 1 or s_num > len(steps):
                    errors.append(
                        f"Defect '{did}' on path '{pid}' has out-of-range step_index={s_num!r} "
                        f"(expected 1..{len(steps)})."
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
            raw_drid = d.get("round_id")
            if raw_drid is not None and not isinstance(raw_drid, str):
                errors.append(f"Defect '{did}' on path '{pid}': round_id must be a string when provided.")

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
                        _normalize_round_status(str(raw_rst))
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
        reachable = _reachable_from_root(data, root_screen, solid_only=False)
        solid_reachable = _reachable_from_root(data, root_screen, solid_only=True)

        # Check mid-path closure and direct_entry requirements
        for pid, entry, steps, is_direct, _ in valid_path_entries:
            if not steps or not entry:
                continue
            prior_reachable = _reachable_from_root(data, root_screen, exclude_path_id=pid, solid_only=False)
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
        sid for sid in screen_ids
        if sid not in referenced_screens and not (sid == root_screen and len(paths_raw) == 0)
    ]
    wcc = _compute_undirected_wcc(screen_ids, all_directed_edges)

    if root_screen and unreachable_screens:
        errors.append(
            f"Unreachable screens from root_screen '{root_screen}': {unreachable_screens}."
        )
    if orphan_screens:
        errors.append(
            f"Orphan screens not traversed by any path: {orphan_screens}."
        )
    if screen_ids and wcc != 1:
        errors.append(f"Expected 1 connected component rooted at '{root_screen}', found {wcc}.")

    errors.extend(_load_interaction_pairs().validate_pairs_and_divergences_in_map(data))

    # Deduplicate error messages preserving order
    dedup_errors: list[str] = []
    seen_err: set[str] = set()
    for err in errors:
        if err not in seen_err:
            seen_err.add(err)
            dedup_errors.append(err)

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


def _merge_carried_divergences_into_map(map_path: str, payload: dict[str, Any]) -> None:
    """Import `<map_dir>/carried_divergences.json` produced by `sync-diff` when present."""
    map_dir = os.path.dirname(os.path.abspath(map_path))
    staged_path = os.path.join(map_dir, "carried_divergences.json")
    if not os.path.isfile(staged_path):
        return
    try:
        with open(staged_path, "r", encoding="utf-8") as fh:
            staged = json.load(fh)
    except (OSError, ValueError):
        return
    incoming = [d for d in (staged.get("divergences") or []) if isinstance(d, dict) and d.get("divergence_id")]
    if not incoming:
        return
    existing = {
        str(d.get("divergence_id")): d
        for d in (payload.get("divergences") or [])
        if isinstance(d, dict) and d.get("divergence_id")
    }
    for div in incoming:
        did = str(div["divergence_id"])
        if did not in existing:
            existing[did] = div
    payload["divergences"] = list(existing.values())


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
    """
    Initialize `<session_dir>/exploration_map.json` with a required canonical `root_screen`.
    Idempotent unless `force=True`, and automatically imports `carried_divergences.json`
    written by an earlier `interaction_pairs.py sync-diff` step.
    """
    root_sid = validate_screen_id(root_screen, "root_screen")
    now = utc_now_iso()
    sources = [s.strip() for s in (discovery_sources or []) if s.strip()]
    if not sources:
        sources = ["accessibility_tree", "design_spec", "source_code"]

    if os.path.isfile(map_path) and not force:
        payload = load_map(map_path)
        payload["session_id"] = session_id or payload.get("session_id") or ""
        payload["app_name"] = app_name or payload.get("app_name") or ""
        payload["platform"] = platform or payload.get("platform") or ""
        if not payload.get("root_screen"):
            payload["root_screen"] = root_sid
        _ensure_screen(payload, str(payload["root_screen"]), title=root_title)
        _merge_carried_divergences_into_map(map_path, payload)
        save_map(map_path, payload)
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
    _ensure_screen(payload, root_sid, title=root_title)
    _merge_carried_divergences_into_map(map_path, payload)
    save_map(map_path, payload)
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
    scr = _ensure_screen(data, screen_id, title=title)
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
    _ensure_screen(candidate, new_root, title=title)
    if title and title.strip():
        _ensure_screen(candidate, new_root)["title"] = title.strip()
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
            f"Cannot switch root_screen to '{new_root}' without breaking connectivity: "
            + "; ".join(diag["errors"])
        )

    save_map(map_path, candidate)
    return diag


def delete_screen(map_path: str, screen_id: str) -> dict[str, Any]:
    """Remove an unreferenced non-root canonical screen from `exploration_map.json`."""
    data = load_map(map_path)
    sid = validate_screen_id(screen_id, "screen_id")
    root_screen = str(data.get("root_screen") or "").strip()
    if sid == root_screen:
        raise ValueError(f"Cannot delete root_screen '{sid}'.")

    screens = data.get("screens") or []
    if not any(isinstance(s, dict) and s.get("screen_id") == sid for s in screens):
        raise KeyError(f"Screen not found: {sid}")

    for p in data.get("paths") or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("path_id") or "")
        if sid in _path_traversed_screens(p) or str(p.get("focus_screen") or "") == sid:
            raise ValueError(f"Cannot delete screen '{sid}'; still referenced by path '{pid}'.")
        for d in p.get("defects") or []:
            if isinstance(d, dict) and str(d.get("scene_screen") or "") == sid:
                raise ValueError(
                    f"Cannot delete screen '{sid}'; still referenced by defect '{d.get('defect_id')}' on path '{pid}'."
                )

    data["screens"] = [s for s in screens if not (isinstance(s, dict) and s.get("screen_id") == sid)]
    save_map(map_path, data)
    return {"deleted_screen": sid, "remaining_screens": len(data["screens"])}


def delete_path(
    map_path: str,
    path_id: str,
    prune_orphan_screens: bool = False,
) -> dict[str, Any]:
    """Delete an exploration path without stranding downstream non-direct-entry paths."""
    data = load_map(map_path)
    paths = data.get("paths") or []
    idx_to_remove = None
    for idx, p in enumerate(paths):
        if isinstance(p, dict) and p.get("path_id") == path_id:
            idx_to_remove = idx
            break
    if idx_to_remove is None:
        raise KeyError(f"Exploration path not found: {path_id}")

    candidate = json.loads(json.dumps(data))
    del candidate["paths"][idx_to_remove]
    if isinstance(candidate.get("rounds"), list):
        for r_item in candidate["rounds"]:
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
            keep_ids |= _path_traversed_screens(p)
            fs = str(p.get("focus_screen") or "").strip()
            if fs:
                keep_ids.add(fs)
            for d in p.get("defects") or []:
                sc = str(d.get("scene_screen") or "").strip()
                if sc:
                    keep_ids.add(sc)
        candidate["screens"] = [
            s for s in (candidate.get("screens") or [])
            if isinstance(s, dict) and s.get("screen_id") in keep_ids
        ]

    diag = validate_map_data(candidate)
    if not diag["valid"]:
        raise ValueError(
            f"Cannot delete path '{path_id}': " + "; ".join(diag["errors"])
        )

    save_map(map_path, candidate)
    return {
        "deleted_path": path_id,
        "remaining_paths": len(candidate["paths"]),
        "remaining_screens": len(candidate["screens"]),
    }


def _normalize_steps(raw_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize ordered exploration steps with consecutive 1-based step_index and valid slugs."""
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"Step {idx} must be a JSON object.")
        u = validate_screen_id(raw.get("from_screen"), f"steps[{idx}].from_screen")
        v = validate_screen_id(raw.get("to_screen"), f"steps[{idx}].to_screen")
        step: dict[str, Any] = {
            "step_index": idx,
            "from_screen": u,
            "to_screen": v,
            "action": str(raw.get("action") or "").strip(),
            "accessibility_target": str(raw.get("accessibility_target") or "").strip(),
            "expected_outcome": str(raw.get("expected_outcome") or "").strip(),
        }
        if raw.get("reference_scenario"):
            step["reference_scenario"] = str(raw["reference_scenario"]).strip()
        if raw.get("interaction_pair") is not None:
            step["interaction_pair"] = _load_interaction_pairs().normalize_interaction_pair(
                raw["interaction_pair"], f"steps[{idx}].interaction_pair"
            )
        normalized.append(step)
    return normalized


def _normalize_tags(raw_tags: list[str] | str | None) -> list[str] | None:
    if raw_tags is None:
        return None
    if isinstance(raw_tags, str):
        items = [t.strip() for t in raw_tags.split(",") if t.strip()]
    else:
        items = [str(t).strip() for t in raw_tags if str(t).strip()]
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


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

    paths: list[dict[str, Any]] = data.setdefault("paths", [])
    existing: dict[str, Any] | None = None
    for item in paths:
        if item.get("path_id") == path_id:
            existing = item
            break

    if steps is not None:
        effective_steps = _normalize_steps(steps)
    elif existing is not None:
        effective_steps = _normalize_steps(list(existing.get("steps") or []))
    else:
        effective_steps = []

    if len(effective_steps) == 0:
        raise ValueError(
            f"Path '{path_id}' must include at least one step in `steps` "
            "(for root-only checks, add a self-step from root_screen to root_screen)."
        )

    first_from = effective_steps[0]["from_screen"]
    explicit_entry = entry_screen.strip()
    if explicit_entry:
        resolved_entry = validate_screen_id(explicit_entry, "entry_screen")
        if resolved_entry != first_from:
            raise ValueError(
                f"Path '{path_id}' entry_screen '{resolved_entry}' must match steps[0].from_screen '{first_from}'."
            )
    else:
        resolved_entry = first_from

    if direct_entry is not None:
        resolved_direct = bool(direct_entry)
    elif existing is not None:
        resolved_direct = bool(existing.get("direct_entry", False))
    else:
        resolved_direct = False

    if resolved_entry == root_screen:
        resolved_direct = False

    prior_reachable = _reachable_from_root(data, root_screen, exclude_path_id=path_id, solid_only=False)
    if resolved_entry != root_screen and not resolved_direct and resolved_entry not in prior_reachable:
        raise ValueError(
            f"Path '{path_id}' entry_screen '{resolved_entry}' is not reachable from root_screen '{root_screen}'. "
            "Start from a reachable screen, add bridging steps, or pass direct_entry=True (--direct-entry)."
        )

    # Validate step-chain closure within the path
    visited = set(prior_reachable) | {resolved_entry}
    path_screens: set[str] = {resolved_entry}
    for step in effective_steps:
        u = step["from_screen"]
        v = step["to_screen"]
        if u not in visited:
            raise ValueError(
                f"Path '{path_id}' step {step['step_index']} starts at disconnected screen '{u}' "
                "(not reachable from prior steps or root_screen)."
            )
        visited.add(v)
        path_screens.add(u)
        path_screens.add(v)

    if focus_screen is not None:
        raw_focus = focus_screen.strip()
        if raw_focus:
            resolved_focus = validate_screen_id(raw_focus, "focus_screen")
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

    # Validate existing defects still fit if steps were replaced
    if existing is not None and steps is not None:
        for d in existing.get("defects") or []:
            if not isinstance(d, dict):
                continue
            did = str(d.get("defect_id") or "")
            sc = str(d.get("scene_screen") or "").strip()
            if sc and sc not in path_screens:
                raise ValueError(
                    f"Updating steps on path '{path_id}' would orphan defect '{did}' scene_screen '{sc}'."
                )
            si = d.get("step_index")
            if si is not None and (not isinstance(si, int) or si < 1 or si > len(effective_steps)):
                raise ValueError(
                    f"Updating steps on path '{path_id}' would invalidate defect '{did}' step_index={si}."
                )

    candidate = json.loads(json.dumps(data))
    _ensure_screen(candidate, resolved_entry)
    for step in effective_steps:
        _ensure_screen(candidate, step["from_screen"])
        _ensure_screen(candidate, step["to_screen"])

    norm_tags = _normalize_tags(tags)
    cand_paths: list[dict[str, Any]] = candidate.setdefault("paths", [])
    cand_existing: dict[str, Any] | None = None
    for item in cand_paths:
        if item.get("path_id") == path_id:
            cand_existing = item
            break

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
        cand_existing["priority"] = priority
        cand_existing["status"] = status
        cand_existing["entry_screen"] = resolved_entry
        cand_existing["focus_screen"] = resolved_focus
        cand_existing["direct_entry"] = resolved_direct
        if discovery_source:
            cand_existing["discovery_source"] = discovery_source
        if conditions is not None:
            cand_existing["conditions"] = dict(conditions)
        elif "conditions" not in cand_existing:
            cand_existing["conditions"] = {}
        if norm_tags is not None:
            cand_existing["tags"] = norm_tags
        elif "tags" not in cand_existing:
            cand_existing["tags"] = []
        cand_existing["steps"] = effective_steps
        entry = cand_existing

    # Auto-promote any previously unmatched_interactions whose pair_id is now wired onto effective_steps.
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

    pair_errors = _load_interaction_pairs().validate_pairs_and_divergences_in_map(candidate)
    if pair_errors:
        raise ValueError("; ".join(pair_errors))

    # Ensure updating this path does not strand any downstream non-direct_entry path
    reachable_after = _reachable_from_root(candidate, root_screen, solid_only=False)
    for other in cand_paths:
        if other.get("path_id") == path_id:
            continue
        other_entry = str(other.get("entry_screen") or "").strip()
        if other_entry and other_entry != root_screen and not other.get("direct_entry") and other_entry not in reachable_after:
            raise ValueError(
                f"Updating path '{path_id}' would strand downstream path '{other.get('path_id')}' "
                f"(entry_screen '{other_entry}' becomes unreachable from root_screen '{root_screen}')."
            )

    save_map(map_path, candidate)
    return entry


def set_path_status(map_path: str, path_id: str, status: str) -> dict[str, Any]:
    """Update the status of an exploration path."""
    if status not in VALID_PATH_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_PATH_STATUSES}")
    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    path_entry["status"] = status
    save_map(map_path, data)
    return path_entry


def record_baseline(
    map_path: str,
    path_id: str,
    overview_frame: str,
    run_dir: str = "",
    case_id: str = "",
    video: str | None = None,
    note: str = "",
    force: bool = False,
    round_id: str | None = None,
    source_frame: str | None = None,
    source_note: str = "",
) -> dict[str, Any]:
    """
    Record the initial entrance overview baseline snapshot.

    Preserves the first recorded baseline unless `force=True` so subsequent
    retry captures never overwrite the original "Before" state.
    """
    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    now = utc_now_iso()
    if source_frame:
        anchor_dir = os.path.dirname(os.path.abspath(map_path))
        _load_interaction_pairs().validate_image_reference(
            source_frame, anchor_dir=anchor_dir, field_name="source_frame"
        )
        path_entry["source_reference"] = {
            "overview_frame": source_frame,
            "note": source_note,
            "recorded_at": now,
        }
    if path_entry.get("baseline") is not None and not force:
        if source_frame:
            save_map(map_path, data)
        return {
            "preserved": True,
            "path_id": path_id,
            "baseline": path_entry["baseline"],
        }

    cleaned_round = str(round_id).strip() if round_id and str(round_id).strip() else None
    snapshot: dict[str, Any] = {
        "run_dir": run_dir,
        "case_id": case_id,
        "overview_frame": overview_frame,
        "video": video,
        "note": note,
        "recorded_at": now,
    }
    if cleaned_round:
        snapshot["round_id"] = cleaned_round
        _upsert_round_in_data(data, cleaned_round, path_id=path_id, run_dir=run_dir or None, recorded_at=now)
    path_entry["baseline"] = snapshot
    save_map(map_path, data)
    return {
        "preserved": False,
        "path_id": path_id,
        "baseline": snapshot,
    }


def record_final(
    map_path: str,
    path_id: str,
    overview_frame: str,
    run_dir: str = "",
    case_id: str = "",
    video: str | None = None,
    note: str = "",
    round_id: str | None = None,
) -> dict[str, Any]:
    """Record or refresh the final verified entrance overview snapshot."""
    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    now = utc_now_iso()
    cleaned_round = str(round_id).strip() if round_id and str(round_id).strip() else None
    snapshot: dict[str, Any] = {
        "run_dir": run_dir,
        "case_id": case_id,
        "overview_frame": overview_frame,
        "video": video,
        "note": note,
        "recorded_at": now,
    }
    if cleaned_round:
        snapshot["round_id"] = cleaned_round
        _upsert_round_in_data(data, cleaned_round, path_id=path_id, run_dir=run_dir or None, recorded_at=now)
    path_entry["final"] = snapshot
    save_map(map_path, data)
    return {
        "path_id": path_id,
        "final": snapshot,
    }


def _build_evidence_dict(
    existing: dict[str, Any] | None,
    run_dir: str | None,
    frame: str | None,
    video: str | None,
    clip_start_sec: float | None,
    clip_end_sec: float | None,
    note: str | None,
) -> dict[str, Any]:
    base: dict[str, Any] = dict(existing or {})
    if run_dir is not None:
        base["run_dir"] = run_dir
    elif "run_dir" not in base:
        base["run_dir"] = ""
    if frame is not None:
        base["frame"] = frame
    elif "frame" not in base:
        base["frame"] = None
    if video is not None:
        base["video"] = video
    elif "video" not in base:
        base["video"] = None
    if clip_start_sec is not None:
        base["clip_start_sec"] = clip_start_sec
    elif "clip_start_sec" not in base:
        base["clip_start_sec"] = None
    if clip_end_sec is not None:
        base["clip_end_sec"] = clip_end_sec
    elif "clip_end_sec" not in base:
        base["clip_end_sec"] = None
    if note is not None:
        base["note"] = note
    elif "note" not in base:
        base["note"] = ""
    return base


def _normalize_annotations(raw_annotations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize defect highlight bounding boxes to clamped [0.0, 1.0] coordinates."""
    normalized: list[dict[str, Any]] = []
    for raw in raw_annotations:
        if not isinstance(raw, dict):
            continue
        try:
            x = float(raw.get("x", 0.0))
            y = float(raw.get("y", 0.0))
            w = float(raw.get("w", 0.0))
            h = float(raw.get("h", 0.0))
        except (TypeError, ValueError):
            continue
        x = max(0.0, min(0.99, x))
        y = max(0.0, min(0.99, y))
        w = max(0.01, min(1.0 - x, w))
        h = max(0.01, min(1.0 - y, h))
        side_raw = str(raw.get("side") or "both").strip().lower()
        side = side_raw if side_raw in VALID_ANNOTATION_SIDES else "both"
        src_raw = str(raw.get("source") or "audit").strip().lower()
        source = src_raw if src_raw in VALID_ANNOTATION_SOURCES else "audit"
        entry: dict[str, Any] = {
            "x": round(x, 4),
            "y": round(y, 4),
            "w": round(w, 4),
            "h": round(h, 4),
            "label": str(raw.get("label") or "").strip(),
            "side": side,
            "source": source,
        }
        note = str(raw.get("note") or "").strip()
        if note:
            entry["note"] = note
        normalized.append(entry)
    return normalized


def record_defect(
    map_path: str,
    path_id: str,
    defect_id: str,
    title: str | None = None,
    category: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    scene_screen: str | None = None,
    step_index: int | None = None,
    before_frame: str | None = None,
    before_video: str | None = None,
    before_start: float | None = None,
    before_end: float | None = None,
    before_run: str | None = None,
    before_note: str | None = None,
    after_frame: str | None = None,
    after_video: str | None = None,
    after_start: float | None = None,
    after_end: float | None = None,
    after_run: str | None = None,
    after_note: str | None = None,
    what_changed: list[str] | None = None,
    fix_summary: str | None = None,
    changed_files: list[str] | None = None,
    annotations: list[dict[str, Any]] | None = None,
    overwrite_before: bool = False,
    round_id: str | None = None,
    wave: int | None = None,
    source_frame: str | None = None,
    source_note: str | None = None,
) -> dict[str, Any]:
    """
    Record or update a defect with paired before/after evidence on an exploration path.

    Validates that any non-empty `scene_screen` is a registered canonical screen traversed by
    `path_id` (never auto-creating screen nodes), that `step_index` is within `1..len(steps)`,
    and that human-facing copy (`title`, `before_note`, `after_note`, and `what_changed` bullets)
    obeys Change-First and copy-hygiene guardrails.
    """
    if category is not None and category not in VALID_DEFECT_CATEGORIES:
        raise ValueError(f"Invalid category '{category}'; expected one of {VALID_DEFECT_CATEGORIES}")
    if severity is not None and severity not in VALID_DEFECT_SEVERITIES:
        raise ValueError(f"Invalid severity '{severity}'; expected one of {VALID_DEFECT_SEVERITIES}")
    if status is not None and status not in VALID_DEFECT_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_DEFECT_STATUSES}")
    if title is not None and title.strip():
        validate_human_defect_text(title, "title")
    if before_note is not None and before_note.strip():
        validate_human_defect_text(before_note, "before_note")
    if after_note is not None and after_note.strip():
        validate_human_defect_text(after_note, "after_note")
    cleaned_what_changed: list[str] | None = (
        normalize_and_validate_what_changed(what_changed) if what_changed is not None else None
    )

    data = load_map(map_path)
    path_entry = _find_path(data, path_id)
    registered_screens = {
        str(s.get("screen_id") or "")
        for s in (data.get("screens") or [])
        if isinstance(s, dict)
    }
    path_screens = _path_traversed_screens(path_entry)
    steps_count = len(path_entry.get("steps") or [])

    resolved_scene: str | None = None
    if scene_screen is not None:
        raw_scene = scene_screen.strip()
        if raw_scene:
            sid = validate_screen_id(raw_scene, "scene_screen")
            if sid not in registered_screens:
                raise ValueError(
                    f"Unknown scene_screen '{sid}'; register canonical screens via upsert-path/upsert-screen "
                    "instead of inventing screen names in record-defect."
                )
            if sid not in path_screens:
                raise ValueError(
                    f"scene_screen '{sid}' is not traversed by path '{path_id}' ({sorted(path_screens)})."
                )
            resolved_scene = sid
        else:
            resolved_scene = ""

    if step_index is not None:
        if step_index < 1 or step_index > steps_count:
            raise ValueError(
                f"step_index={step_index} is out of range for path '{path_id}' (expected 1..{steps_count})."
            )

    defects: list[dict[str, Any]] = path_entry.setdefault("defects", [])
    existing: dict[str, Any] | None = None
    for d in defects:
        if d.get("defect_id") == defect_id:
            existing = d
            break

    now = utc_now_iso()
    cleaned_round = str(round_id).strip() if (round_id is not None and str(round_id).strip()) else None
    if wave is not None and (not isinstance(wave, int) or wave <= 0):
        raise ValueError(f"wave must be a positive integer (got {wave!r}).")
    prior_context: dict[str, str] | None = None
    if existing is None:
        if not title or not title.strip():
            raise ValueError("--title is required when creating a new defect")
        before_obj = _build_evidence_dict(
            None, before_run, before_frame, before_video, before_start, before_end, before_note
        )
        has_after = any(
            v is not None for v in (after_frame, after_video, after_start, after_end, after_run, after_note)
        )
        after_obj = (
            _build_evidence_dict(
                None, after_run, after_frame, after_video, after_start, after_end, after_note
            )
            if has_after
            else None
        )
        defect_obj: dict[str, Any] = {
            "defect_id": defect_id,
            "path_id": path_id,
            "scene_screen": resolved_scene or "",
            "step_index": step_index,
            "title": title.strip(),
            "category": category or "static",
            "severity": severity or "medium",
            "status": status or ("fixed" if has_after else "open"),
            "before": before_obj,
            "after": after_obj,
            "what_changed": list(cleaned_what_changed or []),
            "fix_summary": fix_summary or "",
            "changed_files": list(changed_files or []),
            "annotations": _normalize_annotations(annotations or []),
            "created_at": now,
            "updated_at": now,
        }
        if cleaned_round is not None:
            defect_obj["round_id"] = cleaned_round
        if wave is not None:
            defect_obj["wave"] = wave
        if source_frame:
            anchor_dir = os.path.dirname(os.path.abspath(map_path))
            _load_interaction_pairs().validate_image_reference(
                source_frame, anchor_dir=anchor_dir, field_name="source_frame"
            )
            defect_obj["source_reference"] = {"frame": source_frame, "note": source_note or ""}
        defects.append(defect_obj)
    else:
        prev_title = str(existing.get("title") or "")
        prev_before_note = str((existing.get("before") or {}).get("note") or "")
        if title and title.strip():
            existing["title"] = title.strip()
        if category is not None:
            existing["category"] = category
        if severity is not None:
            existing["severity"] = severity
        if status is not None:
            existing["status"] = status
        if resolved_scene is not None:
            existing["scene_screen"] = resolved_scene
        if step_index is not None:
            existing["step_index"] = step_index
        if cleaned_round is not None:
            existing["round_id"] = cleaned_round
        if wave is not None:
            existing["wave"] = wave
        has_before_update = any(
            v is not None for v in (before_frame, before_video, before_start, before_end, before_run, before_note)
        )
        if has_before_update and (overwrite_before or not existing.get("before")):
            existing["before"] = _build_evidence_dict(
                existing.get("before"),
                before_run,
                before_frame,
                before_video,
                before_start,
                before_end,
                before_note,
            )
        has_after_update = any(
            v is not None for v in (after_frame, after_video, after_start, after_end, after_run, after_note)
        )
        if has_after_update:
            existing["after"] = _build_evidence_dict(
                existing.get("after"),
                after_run,
                after_frame,
                after_video,
                after_start,
                after_end,
                after_note,
            )
        if cleaned_what_changed is not None:
            existing["what_changed"] = list(cleaned_what_changed)
        else:
            existing.setdefault("what_changed", [])
        if fix_summary is not None:
            existing["fix_summary"] = fix_summary
        if changed_files is not None:
            existing["changed_files"] = list(changed_files)
        if annotations is not None:
            existing["annotations"] = _normalize_annotations(annotations)
        if source_frame is not None:
            if source_frame:
                anchor_dir = os.path.dirname(os.path.abspath(map_path))
                _load_interaction_pairs().validate_image_reference(
                    source_frame, anchor_dir=anchor_dir, field_name="source_frame"
                )
            existing["source_reference"] = {"frame": source_frame, "note": source_note or ""}
        existing["updated_at"] = now
        defect_obj = existing
        if defect_obj.get("status") == "fixed":
            prior_context = {"title": prev_title, "before_note": prev_before_note}

    eff_round = str(defect_obj.get("round_id") or "").strip()
    if eff_round:
        _upsert_round_in_data(
            data,
            eff_round,
            wave=defect_obj.get("wave") if isinstance(defect_obj.get("wave"), int) else None,
            path_id=path_id,
            run_dir=(after_run or before_run) or None,
            defect_ids=[defect_id],
            recorded_at=now,
        )

    save_map(map_path, data)
    if prior_context is not None:
        return {**defect_obj, "prior_context": prior_context}
    return defect_obj


def validate_map(map_path: str) -> dict[str, Any]:
    """Load and validate an exploration_map.json file."""
    return validate_map_data(load_map(map_path))


def summarize_map(map_path: str) -> dict[str, Any]:
    """Compute status, coverage, and single-root connectivity summary for `exploration_map.json`."""
    data = load_map(map_path)
    paths: list[dict[str, Any]] = data.get("paths", [])
    screens: list[dict[str, Any]] = data.get("screens", [])
    diag = validate_map_data(data)

    paths_by_status: dict[str, int] = {k: 0 for k in VALID_PATH_STATUSES}
    defects_by_status: dict[str, int] = {k: 0 for k in VALID_DEFECT_STATUSES}
    defects_by_category: dict[str, int] = {k: 0 for k in VALID_DEFECT_CATEGORIES}

    total_defects = 0
    next_pending: str | None = None
    priority_rank = {"P0": 0, "P1": 1, "P2": 2}

    pending_candidates: list[tuple[int, int, str]] = []
    for idx, p in enumerate(paths):
        st = str(p.get("status", "pending"))
        paths_by_status[st] = paths_by_status.get(st, 0) + 1
        if st in ("pending", "in_progress"):
            prio = priority_rank.get(str(p.get("priority", "P1")), 1)
            pending_candidates.append((prio, idx, str(p["path_id"])))
        for d in p.get("defects", []):
            total_defects += 1
            dst = str(d.get("status", "open"))
            dcat = str(d.get("category", "static"))
            defects_by_status[dst] = defects_by_status.get(dst, 0) + 1
            defects_by_category[dcat] = defects_by_category.get(dcat, 0) + 1

    if pending_candidates:
        pending_candidates.sort()
        next_pending = pending_candidates[0][2]

    rounds_list: list[dict[str, Any]] = data.get("rounds") if isinstance(data.get("rounds"), list) else []
    round_ids_seen: set[str] = {
        str(r.get("round_id")).strip()
        for r in rounds_list
        if isinstance(r, dict) and str(r.get("round_id") or "").strip()
    }
    refined_round_ids: set[str] = {
        str(r.get("round_id")).strip()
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
    pair_cov = _load_interaction_pairs().summarize_pairs_in_map(data)
    if pair_cov is not None:
        summary_out["pair_coverage"] = pair_cov
    if data.get("divergences"):
        summary_out["divergence_count"] = len(data["divergences"])
    return summary_out


def _parse_json_list_arg(raw: str | None, flag_name: str = "--steps-json") -> list[dict[str, Any]] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return []
    if os.path.isfile(stripped):
        with open(stripped, "r", encoding="utf-8") as fh:
            parsed = json.load(fh)
    else:
        parsed = json.loads(stripped)
    if not isinstance(parsed, list):
        raise ValueError(f"{flag_name} must decode to a JSON array of objects")
    return parsed


def _parse_json_object_arg(raw: str | None, flag_name: str = "--conditions-json") -> dict[str, Any] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return {}
    if os.path.isfile(stripped):
        with open(stripped, "r", encoding="utf-8") as fh:
            parsed = json.load(fh)
    else:
        parsed = json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must decode to a JSON object")
    return parsed


def _parse_steps_arg(raw: str | None) -> list[dict[str, Any]] | None:
    return _parse_json_list_arg(raw, flag_name="--steps-json")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage single-rooted autonomous exploration paths and Before/After evidence for auto-refine."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize exploration_map.json with a required single root screen.")
    p_init.add_argument("--map", required=True, help="Path to exploration_map.json.")
    p_init.add_argument("--session-id", required=True)
    p_init.add_argument("--app-name", required=True)
    p_init.add_argument("--platform", required=True)
    p_init.add_argument("--root-screen", required=True, help="Canonical slug of the single app launch screen.")
    p_init.add_argument("--root-title", default=None, help="Optional display title for root_screen.")
    p_init.add_argument("--discovery-source", action="append", default=[])
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing exploration_map.json.")

    p_root = sub.add_parser("set-root-screen", help="Switch root_screen while preserving connectivity.")
    p_root.add_argument("--map", required=True)
    p_root.add_argument("--root-screen", required=True)
    p_root.add_argument("--title", default=None)
    p_root.add_argument(
        "--auto-direct-entry-prev-root",
        action="store_true",
        help="Automatically mark paths starting at the previous root_screen as direct_entry=True.",
    )

    p_scr = sub.add_parser("upsert-screen", help="Create or update a canonical screen node.")
    p_scr.add_argument("--map", required=True)
    p_scr.add_argument("--screen-id", required=True)
    p_scr.add_argument("--title", required=True)
    p_scr.add_argument("--description", default="")
    p_scr.add_argument("--accessibility-summary", default="")
    p_scr.add_argument("--sample-frame", default=None)

    p_del_scr = sub.add_parser("delete-screen", help="Delete an unreferenced non-root screen node.")
    p_del_scr.add_argument("--map", required=True)
    p_del_scr.add_argument("--screen-id", required=True)

    p_path = sub.add_parser("upsert-path", help="Create or update an exploration path.")
    p_path.add_argument("--map", required=True)
    p_path.add_argument("--path-id", required=True)
    p_path.add_argument("--title", required=True)
    p_path.add_argument("--priority", default="P1", choices=list(VALID_PRIORITIES))
    p_path.add_argument("--status", default="pending", choices=list(VALID_PATH_STATUSES))
    p_path.add_argument("--entry-screen", default="")
    p_path.add_argument("--focus-screen", default=None, help="Target scene showcased in Entrance Overview.")
    p_path.add_argument("--discovery-source", default="accessibility_tree")
    p_path.add_argument("--steps-json", default=None, help="JSON array string or path to JSON file.")
    p_path.add_argument("--conditions-json", default=None, help="JSON object string or file describing device/appearance/a11y conditions.")
    p_path.add_argument("--tags", default=None, help="Comma-separated variant tags.")
    direct_grp = p_path.add_mutually_exclusive_group()
    direct_grp.add_argument(
        "--direct-entry",
        dest="direct_entry",
        action="store_true",
        default=None,
        help="Mark path as launching directly into a non-root screen (adds dashed bridge from root_screen until solid steps reach it).",
    )
    direct_grp.add_argument(
        "--no-direct-entry",
        dest="direct_entry",
        action="store_false",
        help="Require entry_screen to be reachable from root_screen via existing steps.",
    )

    p_del_path = sub.add_parser("delete-path", help="Delete an exploration path without breaking downstream paths.")
    p_del_path.add_argument("--map", required=True)
    p_del_path.add_argument("--path-id", required=True)
    p_del_path.add_argument("--prune-orphan-screens", action="store_true")

    p_st = sub.add_parser("set-path-status", help="Set exploration path status.")
    p_st.add_argument("--map", required=True)
    p_st.add_argument("--path-id", required=True)
    p_st.add_argument("--status", required=True, choices=list(VALID_PATH_STATUSES))

    p_base = sub.add_parser("record-baseline", help="Record entrance overview before-campaign baseline.")
    p_base.add_argument("--map", required=True)
    p_base.add_argument("--path-id", required=True)
    p_base.add_argument("--overview-frame", required=True)
    p_base.add_argument("--run-dir", default="")
    p_base.add_argument("--case-id", default="")
    p_base.add_argument("--video", default=None)
    p_base.add_argument("--note", default="")
    p_base.add_argument("--force", action="store_true")
    p_base.add_argument("--round-id", default=None, help="Optional refinement round ID recording this baseline.")
    p_base.add_argument("--source-frame", default=None, help="Optional source/wireframe reference frame for Entrance Overview.")
    p_base.add_argument("--source-note", default="", help="Optional note for --source-frame.")

    p_fin = sub.add_parser("record-final", help="Record entrance overview verified final snapshot.")
    p_fin.add_argument("--map", required=True)
    p_fin.add_argument("--path-id", required=True)
    p_fin.add_argument("--overview-frame", required=True)
    p_fin.add_argument("--run-dir", default="")
    p_fin.add_argument("--case-id", default="")
    p_fin.add_argument("--video", default=None)
    p_fin.add_argument("--note", default="")
    p_fin.add_argument("--round-id", default=None, help="Optional refinement round ID recording this final snapshot.")

    p_rnd = sub.add_parser("record-round", help="Create or update a refinement round entry on the shared map.")
    p_rnd.add_argument("--map", required=True)
    p_rnd.add_argument("--round-id", required=True)
    p_rnd.add_argument("--round-index", type=int, default=None)
    p_rnd.add_argument("--wave", type=int, default=None)
    p_rnd.add_argument("--path-id", default=None)
    p_rnd.add_argument("--path-ids", default=None, help="Comma-separated path IDs exercised in this round.")
    p_rnd.add_argument("--status", default=None)
    p_rnd.add_argument("--duration-sec", type=float, default=None)
    p_rnd.add_argument("--run-dir", default=None)
    p_rnd.add_argument("--defect-ids", default=None, help="Comma-separated defect IDs resolved in this round.")
    p_rnd.add_argument("--notes", default=None)
    p_rnd.add_argument("--recorded-at", default=None)

    p_def = sub.add_parser("record-defect", help="Record or update defect before/after evidence.")
    p_def.add_argument("--map", required=True)
    p_def.add_argument("--path-id", required=True)
    p_def.add_argument("--defect-id", required=True)
    p_def.add_argument("--title", default=None)
    p_def.add_argument("--category", default=None, choices=list(VALID_DEFECT_CATEGORIES))
    p_def.add_argument("--severity", default=None, choices=list(VALID_DEFECT_SEVERITIES))
    p_def.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES))
    p_def.add_argument("--scene-screen", default=None)
    p_def.add_argument("--step-index", type=int, default=None)
    p_def.add_argument("--before-frame", default=None)
    p_def.add_argument("--before-video", default=None)
    p_def.add_argument("--before-start", type=float, default=None)
    p_def.add_argument("--before-end", type=float, default=None)
    p_def.add_argument("--before-run", default=None)
    p_def.add_argument("--before-note", default=None)
    p_def.add_argument("--after-frame", default=None)
    p_def.add_argument("--after-video", default=None)
    p_def.add_argument("--after-start", type=float, default=None)
    p_def.add_argument("--after-end", type=float, default=None)
    p_def.add_argument("--after-run", default=None)
    p_def.add_argument("--after-note", default=None)
    p_def.add_argument(
        "--what-changed",
        action="append",
        default=None,
        help=(
            "Repeatable Change-First, Condition-After bullet explaining what visually changed in "
            "concise, grammatically complete, plain-language sentences using standard UI terminology."
        ),
    )
    p_def.add_argument(
        "--what-changed-json",
        default=None,
        help="JSON array string or path to JSON file of what_changed bullet strings.",
    )
    p_def.add_argument("--fix-summary", default=None)
    p_def.add_argument("--changed-files", default=None, help="Comma-separated file paths.")
    p_def.add_argument(
        "--annotations-json",
        default=None,
        help="JSON array string or path to JSON file of normalized defect highlight boxes.",
    )
    p_def.add_argument("--overwrite-before", action="store_true")
    p_def.add_argument("--round-id", default=None, help="Optional refinement round ID that discovered/fixed this defect.")
    p_def.add_argument("--wave", type=int, default=None, help="Optional wave index associated with this defect.")
    p_def.add_argument("--source-frame", default=None, help="Optional source/wireframe reference frame for 3-way comparison.")
    p_def.add_argument("--source-note", default=None, help="Optional note for --source-frame.")

    p_val = sub.add_parser("validate", help="Validate single-root connectivity and schema invariants.")
    p_val.add_argument("--map", required=True)

    p_sum = sub.add_parser("summary", help="Print JSON summary of exploration map.")
    p_sum.add_argument("--map", required=True)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    try:
        if args.command == "init":
            out = init_exploration_map(
                map_path=args.map,
                session_id=args.session_id,
                app_name=args.app_name,
                platform=args.platform,
                root_screen=args.root_screen,
                root_title=args.root_title,
                discovery_sources=args.discovery_source,
                force=args.force,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "set-root-screen":
            out = set_root_screen(
                map_path=args.map,
                root_screen=args.root_screen,
                title=args.title,
                auto_direct_entry_prev_root=args.auto_direct_entry_prev_root,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "upsert-screen":
            out = upsert_screen(
                map_path=args.map,
                screen_id=args.screen_id,
                title=args.title,
                description=args.description,
                accessibility_summary=args.accessibility_summary,
                sample_frame=args.sample_frame,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "delete-screen":
            out = delete_screen(map_path=args.map, screen_id=args.screen_id)
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "upsert-path":
            out = upsert_path(
                map_path=args.map,
                path_id=args.path_id,
                title=args.title,
                priority=args.priority,
                status=args.status,
                entry_screen=args.entry_screen,
                discovery_source=args.discovery_source,
                steps=_parse_steps_arg(args.steps_json),
                direct_entry=args.direct_entry,
                focus_screen=args.focus_screen,
                conditions=_parse_json_object_arg(args.conditions_json, flag_name="--conditions-json"),
                tags=args.tags,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "delete-path":
            out = delete_path(
                map_path=args.map,
                path_id=args.path_id,
                prune_orphan_screens=args.prune_orphan_screens,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "set-path-status":
            out = set_path_status(map_path=args.map, path_id=args.path_id, status=args.status)
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "record-baseline":
            out = record_baseline(
                map_path=args.map,
                path_id=args.path_id,
                overview_frame=args.overview_frame,
                run_dir=args.run_dir,
                case_id=args.case_id,
                video=args.video,
                note=args.note,
                force=args.force,
                round_id=args.round_id,
                source_frame=args.source_frame,
                source_note=args.source_note,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "record-final":
            out = record_final(
                map_path=args.map,
                path_id=args.path_id,
                overview_frame=args.overview_frame,
                run_dir=args.run_dir,
                case_id=args.case_id,
                video=args.video,
                note=args.note,
                round_id=args.round_id,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "record-round":
            pids = [p.strip() for p in args.path_ids.split(",") if p.strip()] if args.path_ids else None
            dids = [d.strip() for d in args.defect_ids.split(",") if d.strip()] if args.defect_ids else None
            out = upsert_round(
                map_path=args.map,
                round_id=args.round_id,
                round_index=args.round_index,
                wave=args.wave,
                path_id=args.path_id,
                path_ids=pids,
                status=args.status,
                duration_sec=args.duration_sec,
                run_dir=args.run_dir,
                defect_ids=dids,
                notes=args.notes,
                recorded_at=args.recorded_at,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "record-defect":
            changed = (
                [c.strip() for c in args.changed_files.split(",") if c.strip()]
                if args.changed_files is not None
                else None
            )
            wc_json = _parse_json_list_arg(args.what_changed_json, flag_name="--what-changed-json")
            wc_items: list[str] | None = None
            if wc_json is not None or args.what_changed is not None:
                wc_items = list(wc_json or []) + list(args.what_changed or [])
            out = record_defect(
                map_path=args.map,
                path_id=args.path_id,
                defect_id=args.defect_id,
                title=args.title,
                category=args.category,
                severity=args.severity,
                status=args.status,
                scene_screen=args.scene_screen,
                step_index=args.step_index,
                before_frame=args.before_frame,
                before_video=args.before_video,
                before_start=args.before_start,
                before_end=args.before_end,
                before_run=args.before_run,
                before_note=args.before_note,
                after_frame=args.after_frame,
                after_video=args.after_video,
                after_start=args.after_start,
                after_end=args.after_end,
                after_run=args.after_run,
                after_note=args.after_note,
                what_changed=wc_items,
                fix_summary=args.fix_summary,
                changed_files=changed,
                annotations=_parse_json_list_arg(args.annotations_json, flag_name="--annotations-json"),
                overwrite_before=args.overwrite_before,
                round_id=args.round_id,
                wave=args.wave,
                source_frame=args.source_frame,
                source_note=args.source_note,
            )
            print(json.dumps(out, indent=2))
            return 0

        if args.command == "validate":
            diag = validate_map(args.map)
            print(json.dumps(diag, indent=2))
            return 0 if diag["valid"] else 2

        if args.command == "summary":
            print(json.dumps(summarize_map(args.map), indent=2))
            return 0
    except (ValueError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    return 1


if __name__ == "__main__":
    sys.exit(main())
