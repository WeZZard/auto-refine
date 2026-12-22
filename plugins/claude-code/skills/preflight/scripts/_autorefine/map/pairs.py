"""Interaction-pair schema, divergence records, and unmatched source interactions."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso, validate_slug

VALID_PAIR_MODES = ("static", "interaction")
VALID_PAIR_STATES = ("not_captured", "captured", "judged", "unmatched")
VALID_INPUT_KINDS = ("click", "key", "touch", "gesture", "device_control", "type_text", "none")
VALID_INPUT_PATHS = ("hardware", "xcuitest", "simulator_control", "browser", "accessibility", "none")


def normalize_interaction_pair(raw: dict[str, Any], context: str = "interaction_pair") -> dict[str, Any]:
    """Validate and normalize an `interaction_pair` dictionary on an exploration step."""
    if not isinstance(raw, dict):
        raise ValueError(f"{context} must be a JSON object.")
    pair_id = validate_slug(raw.get("pair_id"), f"{context}.pair_id")
    scenario_id = validate_slug(raw.get("scenario_id") or pair_id, f"{context}.scenario_id")
    mode = str(raw.get("mode") or "interaction").strip().lower()
    if mode not in VALID_PAIR_MODES:
        raise ValueError(f"{context}.mode '{mode}' must be one of {VALID_PAIR_MODES}")

    state = str(raw.get("state") or "not_captured").strip().lower()
    if state not in VALID_PAIR_STATES:
        raise ValueError(f"{context}.state '{state}' must be one of {VALID_PAIR_STATES}")

    def _norm_input(inp: Any, side: str, allow_path: bool) -> dict[str, Any]:
        obj = inp if isinstance(inp, dict) else {}
        kind = str(obj.get("kind") or ("none" if mode == "static" else "click")).strip().lower()
        if kind not in VALID_INPUT_KINDS:
            raise ValueError(f"{context}.{side}.kind '{kind}' must be one of {VALID_INPUT_KINDS}")
        res: dict[str, Any] = {
            "kind": kind,
            "target": str(obj.get("target") or "").strip(),
            "description": str(obj.get("description") or "").strip(),
        }
        if allow_path:
            path = str(obj.get("path") or ("none" if kind == "none" else "hardware")).strip().lower()
            if path not in VALID_INPUT_PATHS:
                raise ValueError(f"{context}.{side}.path '{path}' must be one of {VALID_INPUT_PATHS}")
            if path == "accessibility" and kind != "type_text":
                raise ValueError(
                    f"{context}.{side} uses forbidden 'accessibility' path for non-text input kind '{kind}'."
                )
            res["path"] = path
        return res

    verdict_raw = raw.get("verdict")
    verdict: str | None = None
    if verdict_raw is not None and str(verdict_raw).strip():
        v = str(verdict_raw).strip().lower()
        if v not in ("implemented", "missing", "unresolved"):
            raise ValueError(f"{context}.verdict '{v}' must be implemented, missing, unresolved, or null")
        verdict = v

    judges_out: list[dict[str, Any]] = []
    for j in raw.get("judges") or []:
        if isinstance(j, dict):
            judges_out.append(
                {
                    "judge_id": str(j.get("judge_id") or "").strip(),
                    "verdict": str(j.get("verdict") or "").strip().lower(),
                    "note": str(j.get("note") or "").strip(),
                }
            )

    return {
        "pair_id": pair_id,
        "scenario_id": scenario_id,
        "mode": mode,
        "source_input": _norm_input(raw.get("source_input"), "source_input", allow_path=False),
        "app_input": _norm_input(raw.get("app_input"), "app_input", allow_path=True),
        "state": state,
        "verdict": verdict,
        "judges": judges_out,
    }


def validate_pairs_and_divergences_in_map(map_data: dict[str, Any]) -> list[str]:
    """Validate optional `interaction_pair`, `unmatched_interactions`, and `divergences` on a map."""
    errors: list[str] = []
    seen_pair_ids: set[str] = set()

    for p in map_data.get("paths") or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("path_id") or "<unknown>")
        for idx, step in enumerate(p.get("steps") or [], start=1):
            if not isinstance(step, dict) or step.get("interaction_pair") is None:
                continue
            ctx = f"paths[{pid}].steps[{idx}].interaction_pair"
            try:
                norm = normalize_interaction_pair(step["interaction_pair"], ctx)
                if norm["pair_id"] in seen_pair_ids:
                    errors.append(f"Duplicate pair_id '{norm['pair_id']}' in {ctx}.")
                seen_pair_ids.add(norm["pair_id"])
            except ValueError as exc:
                errors.append(str(exc))

    unmatched = map_data.get("unmatched_interactions")
    if unmatched is not None:
        if not isinstance(unmatched, list):
            errors.append("'unmatched_interactions' must be a list when provided.")
        else:
            for idx, item in enumerate(unmatched):
                if not isinstance(item, dict):
                    errors.append(f"unmatched_interactions[{idx}] must be an object.")
                    continue
                try:
                    pid = validate_slug(item.get("pair_id"), f"unmatched_interactions[{idx}].pair_id")
                    if pid in seen_pair_ids:
                        errors.append(f"Duplicate pair_id '{pid}' in unmatched_interactions[{idx}].")
                    seen_pair_ids.add(pid)
                except ValueError as exc:
                    errors.append(str(exc))

    divergences = map_data.get("divergences")
    if divergences is not None:
        if not isinstance(divergences, list):
            errors.append("'divergences' must be a list when provided.")
        else:
            seen_divs: set[str] = set()
            for idx, div in enumerate(divergences):
                if not isinstance(div, dict):
                    errors.append(f"divergences[{idx}] must be an object.")
                    continue
                try:
                    did = validate_slug(div.get("divergence_id"), f"divergences[{idx}].divergence_id")
                    if did in seen_divs:
                        errors.append(f"Duplicate divergence_id '{did}' in divergences[].")
                    seen_divs.add(did)
                except ValueError as exc:
                    errors.append(str(exc))
                if not str(div.get("summary") or "").strip():
                    errors.append(f"divergences[{idx}] requires a non-empty 'summary'.")

    return errors


def summarize_pairs_in_map(map_data: dict[str, Any]) -> dict[str, Any] | None:
    """Summarize interaction-pair coverage across `exploration_map.json` (None when unused)."""
    pairs: list[dict[str, Any]] = []
    for p in map_data.get("paths") or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("path_id") or "")
        for step in p.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("interaction_pair"), dict):
                pair = dict(step["interaction_pair"])
                pair["path_id"] = pid
                pair["step_index"] = step.get("step_index")
                pairs.append(pair)

    unmatched = [dict(u) for u in (map_data.get("unmatched_interactions") or []) if isinstance(u, dict)]
    if not pairs and not unmatched:
        return None

    by_state = {"judged": 0, "captured": 0, "not_captured": 0, "unmatched": len(unmatched)}
    by_verdict = {"implemented": 0, "missing": 0, "unresolved": 0, "unjudged": 0}
    for pair in pairs:
        st = str(pair.get("state") or "not_captured")
        by_state[st] = by_state.get(st, 0) + 1
        if st == "unmatched":
            continue
        v = pair.get("verdict")
        if v in ("implemented", "missing", "unresolved"):
            by_verdict[v] += 1
        else:
            by_verdict["unjudged"] += 1

    return {
        "total_pairs": len(pairs) + len(unmatched),
        "paired_steps": len(pairs),
        "unmatched_count": by_state["unmatched"],
        "by_state": by_state,
        "by_verdict": by_verdict,
        "pairs": pairs,
        "unmatched_interactions": unmatched,
    }


def aggregate_pair_verdict_onto_map(
    map_path: str | None,
    behaviors_path: str,
    pair_id: str | None = None,
) -> bool:
    """Aggregate ALL behaviors sharing `pair_id` onto `exploration_map.json` `interaction_pair`."""
    if not map_path or not os.path.isfile(map_path) or not os.path.isfile(behaviors_path):
        return False
    b_data = load_json(behaviors_path)
    by_pair: dict[str, list[dict[str, Any]]] = {}
    for beh in b_data.get("behaviors") or []:
        if isinstance(beh, dict) and beh.get("pair_id"):
            pid = str(beh["pair_id"])
            if pair_id is None or pid == pair_id:
                by_pair.setdefault(pid, []).append(beh)
    if not by_pair:
        return False

    map_data = load_json(map_path)
    changed = False
    for p in map_data.get("paths") or []:
        for st in (p.get("steps") or []) if isinstance(p, dict) else []:
            ip = st.get("interaction_pair") if isinstance(st, dict) else None
            if not isinstance(ip, dict) or str(ip.get("pair_id") or "") not in by_pair:
                continue
            linked = by_pair[str(ip["pair_id"])]
            statuses = [str(b.get("status") or "pending").lower() for b in linked]
            combined_judges = [
                {
                    "judge_id": f"{b.get('behavior_id')}:{j.get('judge_id')}",
                    "verdict": str(j.get("verdict") or ""),
                    "note": str(j.get("note") or ""),
                }
                for b in linked
                for j in (b.get("judges") or [])
                if isinstance(j, dict)
            ]
            all_have_app_obs = all(
                isinstance(b.get("app_observation"), dict)
                and bool(str((b.get("app_observation") or {}).get("then_app") or "").strip())
                for b in linked
            )
            if all(s == "implemented" for s in statuses):
                ip["state"], ip["verdict"] = "judged", "implemented"
            elif any(s == "missing" for s in statuses):
                ip["state"], ip["verdict"] = "judged", "missing"
            elif any(s == "unresolved" for s in statuses):
                ip["state"], ip["verdict"] = "judged", "unresolved"
            elif any(s == "under_review" for s in statuses) or all_have_app_obs:
                ip["state"], ip["verdict"] = "captured", None
            else:
                ip["state"], ip["verdict"] = "not_captured", None
            ip["judges"] = combined_judges
            changed = True
    if changed:
        save_json(map_path, map_data)
    return changed


def record_divergence(
    map_path: str,
    *,
    divergence_id: str,
    scenario_id: str,
    summary: str,
    rationale: str = "",
    backport_suggestion: str = "",
    path_id: str = "",
    defect_id: str = "",
    changed_files: list[str] | None = None,
) -> dict[str, Any]:
    """Record an intentional app-only fix on `exploration_map.json` for re-sync preservation."""
    did = validate_slug(divergence_id, "divergence_id")
    sid = validate_slug(scenario_id, "scenario_id")
    if not summary.strip():
        raise ValueError("--summary must be non-empty.")

    map_data = load_json(map_path)
    divs: list[dict[str, Any]] = map_data.setdefault("divergences", [])
    now = utc_now_iso()
    entry: dict[str, Any] = {
        "divergence_id": did,
        "scenario_id": sid,
        "path_id": path_id.strip(),
        "defect_id": defect_id.strip(),
        "summary": summary.strip(),
        "rationale": rationale.strip(),
        "backport_suggestion": backport_suggestion.strip() or summary.strip(),
        "changed_files": [str(f).strip() for f in (changed_files or []) if str(f).strip()],
        "updated_at": now,
    }
    for idx, item in enumerate(divs):
        if isinstance(item, dict) and item.get("divergence_id") == did:
            entry["created_at"] = item.get("created_at") or now
            divs[idx] = entry
            break
    else:
        entry["created_at"] = now
        divs.append(entry)
    map_data["updated_at"] = now
    save_json(map_path, map_data)
    return entry


def upsert_unmatched_interaction(
    map_path: str,
    *,
    pair_id: str,
    scenario_id: str,
    description: str,
    source_action: str,
    reason: str = "Not yet implemented in the target app.",
) -> dict[str, Any]:
    """Record a source prototype interaction that has no counterpart in the target app yet."""
    pid = validate_slug(pair_id, "pair_id")
    sid = validate_slug(scenario_id, "scenario_id")
    map_data = load_json(map_path)
    for p in map_data.get("paths") or []:
        for st in (p.get("steps") or []) if isinstance(p, dict) else []:
            ip = st.get("interaction_pair") if isinstance(st, dict) else None
            if isinstance(ip, dict) and ip.get("pair_id") == pid:
                raise ValueError(f"pair_id '{pid}' is already wired onto path '{p.get('path_id')}'.")

    unmatched: list[dict[str, Any]] = map_data.setdefault("unmatched_interactions", [])
    now = utc_now_iso()
    entry = {
        "pair_id": pid,
        "scenario_id": sid,
        "description": description.strip(),
        "source_action": source_action.strip(),
        "reason": reason.strip(),
        "state": "unmatched",
        "updated_at": now,
    }
    for idx, item in enumerate(unmatched):
        if isinstance(item, dict) and item.get("pair_id") == pid:
            unmatched[idx] = entry
            break
    else:
        unmatched.append(entry)
    map_data["updated_at"] = now
    save_json(map_path, map_data)
    return entry
