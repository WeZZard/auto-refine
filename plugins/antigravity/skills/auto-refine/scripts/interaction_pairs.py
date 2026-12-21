#!/usr/bin/env python3
"""
Observed behavior ledger, interaction-pair schema, prototype re-sync change
detection, and app-only divergence record for auto-refine sessions.

Supports:
  - `<session_dir>/behaviors.json`: trajectory artifact recording observed source
    behaviors (`Given` / `When` / `Then`), blind app observations, and two-judge
    verdicts (`pending`, `under_review`, `implemented`, `missing`, `unresolved`).
  - `interaction_pair` metadata on exploration steps + `unmatched_interactions`
    and `divergences` on `exploration_map.json`.
  - Deterministic re-sync diffing across sessions (`sync-diff`) so unchanged
    prototype scenarios with verified capture fingerprints keep their verdicts
    while edited scenarios reopen cleanly without losing app-only fixes.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import sys
from typing import Any

VALID_PAIR_MODES = ("static", "interaction")
VALID_PAIR_STATES = ("not_captured", "captured", "judged", "unmatched")
VALID_BEHAVIOR_STATUSES = ("pending", "under_review", "implemented", "missing", "unresolved")
CLI_MUTABLE_BEHAVIOR_STATUSES = ("pending", "missing", "unresolved")
VALID_BEHAVIOR_ORIGINS = ("recorded_operation", "explicit_document")
VALID_BEHAVIOR_ASPECTS = ("presence", "placement", "motion", "copy", "state", "composite")
VALID_INPUT_KINDS = ("click", "key", "touch", "gesture", "device_control", "type_text", "none")
VALID_INPUT_PATHS = ("hardware", "xcuitest", "simulator_control", "browser", "accessibility", "none")
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
CSS_SELECTOR_LEAK_RE = re.compile(
    r"(?:^|\s)(?:\.[a-z][a-zA-Z0-9_-]{2,}|#[a-z][a-zA-Z0-9_-]{2,}|\[data-[a-z0-9_-]+)"
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_slug(raw: str | None, field_name: str) -> str:
    """Validate lowercase slug identifiers."""
    val = str(raw or "").strip()
    if not val or not SLUG_RE.match(val):
        raise ValueError(f"Invalid {field_name} '{raw}': must match ^[a-z0-9][a-z0-9_-]*$")
    return val


def load_json(path: str) -> dict[str, Any]:
    """Load a UTF-8 JSON object from disk."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def save_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically write a UTF-8 JSON object to disk."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


def sha256_file(path: str) -> str:
    """Return hex SHA-256 of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    """Return hex SHA-256 of a UTF-8 string."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_real_image_file(path: str) -> bool:
    """Verify `path` has a supported image extension and valid image magic header bytes."""
    ext = os.path.splitext(path)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        return False
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if head.startswith(b"\xff\xd8\xff"):
        return True
    if head.startswith((b"GIF87a", b"GIF89a")):
        return True
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    return False


def validate_image_reference(raw_ref: str, *, anchor_dir: str | None = None, field_name: str = "source_frame") -> str:
    """Validate that a frame reference has an image extension and, when resolvable on disk, real image magic bytes."""
    cleaned = (raw_ref or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be non-empty.")
    ext = os.path.splitext(cleaned)[1].lower()
    if ext not in IMAGE_EXTENSIONS:
        raise ValueError(f"{field_name} '{cleaned}' must be an image file ({sorted(IMAGE_EXTENSIONS)}).")
    candidates = [cleaned]
    if anchor_dir:
        candidates.append(os.path.join(anchor_dir, cleaned))
    for cand in candidates:
        if os.path.exists(cand):
            if not is_real_image_file(cand):
                raise ValueError(f"{field_name} '{cleaned}' is not a valid raster image file.")
            return cleaned
    return cleaned


def validate_plain_behavior_text(text: str, field_name: str) -> str:
    """
    Ensure behavior statements describe user-visible behavior rather than
    leaking raw CSS class/ID/data-attribute selectors.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError(f"'{field_name}' must be a non-empty plain-language statement.")
    match = CSS_SELECTOR_LEAK_RE.search(cleaned)
    if match:
        token = match.group(0).strip()
        raise ValueError(
            f"'{field_name}' contains implementation selector '{token}'; "
            "describe what a person sees and does instead of DOM/CSS selectors."
        )
    return cleaned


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
            if not isinstance(step, dict) or "interaction_pair" not in step or step["interaction_pair"] is None:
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
    """
    Summarize interaction-pair coverage across `exploration_map.json`.
    Returns None when the map contains zero paired steps and zero unmatched interactions.
    """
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

    unmatched_raw = map_data.get("unmatched_interactions") or []
    unmatched = [dict(u) for u in unmatched_raw if isinstance(u, dict)]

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

    total = len(pairs) + len(unmatched)
    return {
        "total_pairs": total,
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
    """
    Synchronize `interaction_pair` state and verdict on `exploration_map.json`
    by aggregating ALL behaviors in `behaviors.json` linked to each `pair_id`.
    """
    if not map_path or not os.path.isfile(map_path) or not os.path.isfile(behaviors_path):
        return False
    b_data = load_json(behaviors_path)
    by_pair: dict[str, list[dict[str, Any]]] = {}
    for beh in b_data.get("behaviors") or []:
        if not isinstance(beh, dict):
            continue
        pid = beh.get("pair_id")
        if not pid:
            continue
        if pair_id is not None and pid != pair_id:
            continue
        by_pair.setdefault(str(pid), []).append(beh)

    if not by_pair:
        return False

    map_data = load_json(map_path)
    changed = False
    for p in map_data.get("paths") or []:
        if not isinstance(p, dict):
            continue
        for st in p.get("steps") or []:
            ip = st.get("interaction_pair") if isinstance(st, dict) else None
            if not isinstance(ip, dict):
                continue
            pid = str(ip.get("pair_id") or "")
            if pid not in by_pair:
                continue
            linked = by_pair[pid]
            statuses = [str(b.get("status") or "pending").lower() for b in linked]
            combined_judges: list[dict[str, Any]] = []
            for b in linked:
                for j in b.get("judges") or []:
                    if isinstance(j, dict):
                        combined_judges.append(
                            {
                                "judge_id": f"{b.get('behavior_id')}:{j.get('judge_id')}",
                                "verdict": str(j.get("verdict") or ""),
                                "note": str(j.get("note") or ""),
                            }
                        )
            if all(s == "implemented" for s in statuses):
                ip["state"] = "judged"
                ip["verdict"] = "implemented"
            elif any(s == "missing" for s in statuses):
                ip["state"] = "judged"
                ip["verdict"] = "missing"
            elif any(s == "unresolved" for s in statuses):
                ip["state"] = "judged"
                ip["verdict"] = "unresolved"
            else:
                ip["state"] = "captured"
                ip["verdict"] = None
            ip["judges"] = combined_judges
            changed = True

    if changed:
        save_json(map_path, map_data)
    return changed


def init_behaviors_file(
    behaviors_path: str,
    source_label: str = "wireframe",
    app_label: str = "app",
    *,
    force_reset: bool = False,
) -> dict[str, Any]:
    """
    Initialize `<session_dir>/behaviors.json` trajectory artifact.
    Idempotent by default: preserves existing recorded behaviors unless `force_reset=True`.
    """
    now = utc_now_iso()
    if os.path.isfile(behaviors_path) and not force_reset:
        existing = load_json(behaviors_path)
        if not isinstance(existing.get("behaviors"), list):
            raise ValueError(f"Malformed 'behaviors' field in {behaviors_path}")
        if source_label.strip() and (source_label.strip() != "wireframe" or not existing.get("source_label")):
            existing["source_label"] = source_label.strip()
        if app_label.strip() and (app_label.strip() != "app" or not existing.get("app_label")):
            existing["app_label"] = app_label.strip()
        existing.setdefault("schema_version", 1)
        existing.setdefault("created_at", now)
        existing["updated_at"] = now
        save_json(behaviors_path, existing)
        return existing

    payload: dict[str, Any] = {
        "schema_version": 1,
        "created_at": now,
        "updated_at": now,
        "source_label": source_label.strip() or "wireframe",
        "app_label": app_label.strip() or "app",
        "behaviors": [],
    }
    save_json(behaviors_path, payload)
    return payload


def upsert_behavior(
    behaviors_path: str,
    *,
    behavior_id: str,
    scenario_id: str,
    title: str,
    given: str,
    when: str,
    then_source: str,
    origin: str = "recorded_operation",
    aspect: str = "composite",
    pair_id: str | None = None,
    source_frames: list[str] | None = None,
    motion_summary: str = "",
    source_fingerprint: str = "",
) -> dict[str, Any]:
    """Insert or update an observed behavior in `<session_dir>/behaviors.json`."""
    bid = validate_slug(behavior_id, "behavior_id")
    sid = validate_slug(scenario_id, "scenario_id")
    pid = validate_slug(pair_id, "pair_id") if pair_id else None
    if origin not in VALID_BEHAVIOR_ORIGINS:
        raise ValueError(f"origin '{origin}' must be one of {VALID_BEHAVIOR_ORIGINS}")
    if aspect not in VALID_BEHAVIOR_ASPECTS:
        raise ValueError(f"aspect '{aspect}' must be one of {VALID_BEHAVIOR_ASPECTS}")

    clean_title = validate_plain_behavior_text(title, "title")
    clean_given = validate_plain_behavior_text(given, "given")
    clean_when = validate_plain_behavior_text(when, "when")
    clean_then = validate_plain_behavior_text(then_source, "then_source")

    anchor = os.path.dirname(os.path.abspath(behaviors_path))
    validated_frames = [
        validate_image_reference(str(f), anchor_dir=anchor, field_name="source_frames")
        for f in (source_frames or [])
        if str(f).strip()
    ]

    data = load_json(behaviors_path) if os.path.isfile(behaviors_path) else init_behaviors_file(behaviors_path)
    behaviors: list[dict[str, Any]] = data.setdefault("behaviors", [])
    now = utc_now_iso()

    computed_fp = source_fingerprint.strip() or sha256_text(
        json.dumps(
            {
                "scenario_id": sid,
                "given": clean_given,
                "when": clean_when,
                "then_source": clean_then,
                "motion_summary": motion_summary.strip(),
            },
            sort_keys=True,
        )
    )

    existing: dict[str, Any] | None = None
    for item in behaviors:
        if isinstance(item, dict) and item.get("behavior_id") == bid:
            existing = item
            break

    evidence = {
        "frames": validated_frames,
        "motion_summary": motion_summary.strip(),
        "fingerprint": computed_fp,
    }

    if existing is None:
        entry: dict[str, Any] = {
            "behavior_id": bid,
            "scenario_id": sid,
            "pair_id": pid,
            "origin": origin,
            "aspect": aspect,
            "title": clean_title,
            "given": clean_given,
            "when": clean_when,
            "then_source": clean_then,
            "source_evidence": evidence,
            "app_observation": None,
            "status": "pending",
            "verdict_note": "",
            "judges": [],
            "created_at": now,
            "updated_at": now,
        }
        behaviors.append(entry)
    else:
        prev_fp = str((existing.get("source_evidence") or {}).get("fingerprint") or "")
        existing.update(
            {
                "scenario_id": sid,
                "pair_id": pid if pid is not None else existing.get("pair_id"),
                "origin": origin,
                "aspect": aspect,
                "title": clean_title,
                "given": clean_given,
                "when": clean_when,
                "then_source": clean_then,
                "source_evidence": evidence,
                "updated_at": now,
            }
        )
        if prev_fp and prev_fp != computed_fp:
            existing["status"] = "pending"
            existing["app_observation"] = None
            existing.pop("carried_from_session", None)
            existing.pop("review_state", None)
            existing["judges"] = []
            existing["verdict_note"] = ""
        entry = existing

    data["updated_at"] = now
    save_json(behaviors_path, data)
    return entry


def record_app_observation(
    behaviors_path: str,
    *,
    behavior_id: str,
    then_app: str,
    app_frames: list[str] | None = None,
    observer_id: str = "blind-app-observer",
) -> dict[str, Any]:
    """
    Record what a blind observer saw on the app for `behavior_id`.
    The observer writes `then_app` from the app's recording alone without seeing `then_source`.
    """
    bid = validate_slug(behavior_id, "behavior_id")
    clean_then_app = validate_plain_behavior_text(then_app, "then_app")
    anchor = os.path.dirname(os.path.abspath(behaviors_path))
    validated_frames = [
        validate_image_reference(str(f), anchor_dir=anchor, field_name="app_frames")
        for f in (app_frames or [])
        if str(f).strip()
    ]
    data = load_json(behaviors_path)
    now = utc_now_iso()

    for item in data.get("behaviors") or []:
        if isinstance(item, dict) and item.get("behavior_id") == bid:
            item["app_observation"] = {
                "then_app": clean_then_app,
                "frames": validated_frames,
                "observer_id": observer_id.strip() or "blind-app-observer",
                "observed_at": now,
            }
            item["updated_at"] = now
            data["updated_at"] = now
            save_json(behaviors_path, data)
            return item

    raise KeyError(f"Unknown behavior_id '{bid}' in {behaviors_path}")


def record_behavior_verdict(
    behaviors_path: str,
    *,
    behavior_id: str,
    status: str,
    verdict_note: str = "",
    judges: list[dict[str, Any]] | None = None,
    review_state: dict[str, Any] | None = None,
    _internal_verified_reconcile: bool = False,
) -> dict[str, Any]:
    """
    Record judge verdict for `behavior_id`.
    Marking a behavior `implemented` or `under_review` is restricted to verified
    `pair_audit_jobs.py reconcile` (`_internal_verified_reconcile=True`).
    """
    bid = validate_slug(behavior_id, "behavior_id")
    st = status.strip().lower()
    if st not in VALID_BEHAVIOR_STATUSES:
        raise ValueError(f"status '{status}' must be one of {VALID_BEHAVIOR_STATUSES}")
    if st in ("implemented", "under_review") and not _internal_verified_reconcile:
        raise ValueError(
            f"Direct mutation to status='{st}' is forbidden; run pair_audit_jobs.py reconcile "
            "after a prepared job, blind app observation, and two independent judges."
        )

    data = load_json(behaviors_path)
    now = utc_now_iso()
    for item in data.get("behaviors") or []:
        if isinstance(item, dict) and item.get("behavior_id") == bid:
            item["status"] = st
            item["verdict_note"] = verdict_note.strip()
            if judges is not None:
                item["judges"] = [
                    {
                        "judge_id": str(j.get("judge_id") or "").strip(),
                        "verdict": str(j.get("verdict") or "").strip().lower(),
                        "note": str(j.get("note") or "").strip(),
                    }
                    for j in judges
                    if isinstance(j, dict)
                ]
            if review_state is not None:
                item["review_state"] = review_state
            item["updated_at"] = now
            data["updated_at"] = now
            save_json(behaviors_path, data)
            return item

    raise KeyError(f"Unknown behavior_id '{bid}' in {behaviors_path}")


def summarize_behaviors(behaviors_path: str) -> dict[str, Any] | None:
    """
    Summarize behavior implementation progress and two-judge agreement rate.
    Returns None when `behaviors_path` does not exist; raises ValueError on malformed schema.
    """
    if not os.path.isfile(behaviors_path):
        return None
    data = load_json(behaviors_path)
    raw_list = data.get("behaviors")
    if not isinstance(raw_list, list):
        raise ValueError(f"Malformed behaviors.json at {behaviors_path}: 'behaviors' must be a list.")

    behaviors: list[dict[str, Any]] = []
    for idx, b in enumerate(raw_list):
        if not isinstance(b, dict) or not str(b.get("behavior_id") or "").strip():
            raise ValueError(f"Malformed behavior entry at index {idx} in {behaviors_path}.")
        st = str(b.get("status") or "pending").lower()
        if st not in VALID_BEHAVIOR_STATUSES:
            raise ValueError(f"Invalid status '{st}' on behavior '{b.get('behavior_id')}' in {behaviors_path}.")
        behaviors.append(b)

    counts = {k: 0 for k in VALID_BEHAVIOR_STATUSES}
    missing_list: list[dict[str, str]] = []
    judged_pairs = 0
    initial_agreements = 0

    for b in behaviors:
        st = str(b.get("status") or "pending").lower()
        counts[st] += 1
        if st != "implemented":
            missing_list.append(
                {
                    "behavior_id": str(b.get("behavior_id") or ""),
                    "scenario_id": str(b.get("scenario_id") or ""),
                    "title": str(b.get("title") or ""),
                    "status": st,
                    "verdict_note": str(b.get("verdict_note") or ""),
                }
            )
        judges = [j for j in (b.get("judges") or []) if isinstance(j, dict) and j.get("verdict")]
        if len(judges) >= 2:
            judged_pairs += 1
            if str(judges[0].get("verdict")).lower() == str(judges[1].get("verdict")).lower():
                initial_agreements += 1

    total = len(behaviors)
    all_implemented = total > 0 and counts["implemented"] == total
    agreement_rate = round(initial_agreements / judged_pairs, 4) if judged_pairs > 0 else None

    return {
        "source_label": data.get("source_label") or "wireframe",
        "app_label": data.get("app_label") or "app",
        "total": total,
        "by_status": counts,
        "implemented_count": counts["implemented"],
        "remaining_count": total - counts["implemented"],
        "all_implemented": all_implemented,
        "missing_behaviors": missing_list,
        "judge_agreement": {
            "judged_with_two_judges": judged_pairs,
            "initial_agreements": initial_agreements,
            "agreement_rate": agreement_rate,
        },
    }


def compute_scenario_capture_fingerprints(capture_dir: str) -> dict[str, str]:
    """
    Compute deterministic per-scenario SHA-256 fingerprints from a Product A capture directory.
    Supports flat static captures, interaction subdirectories, and native `run-<N>/slices/` trees.
    """
    root = os.path.abspath(capture_dir)
    if not os.path.isdir(root):
        return {}

    per_scenario: dict[str, list[tuple[str, str]]] = {}

    slices_root = os.path.join(root, "slices")
    if os.path.isdir(slices_root) and os.path.isfile(os.path.join(root, "run_manifest.json")):
        for sid in sorted(os.listdir(slices_root)):
            sdir = os.path.join(slices_root, sid)
            if not os.path.isdir(sdir):
                continue
            for dirpath, _, filenames in os.walk(sdir):
                for fn in sorted(filenames):
                    if fn.endswith(".png"):
                        fp = os.path.join(dirpath, fn)
                        rel = os.path.relpath(fp, sdir).replace(os.sep, "/")
                        per_scenario.setdefault(sid, []).append((rel, sha256_file(fp)))
    else:
        for entry in sorted(os.listdir(root)):
            full = os.path.join(root, entry)
            if os.path.isfile(full):
                stem, ext = os.path.splitext(entry)
                if ext.lower() in (".png", ".txt", ".json") and stem != "inventory":
                    per_scenario.setdefault(stem, []).append((entry, sha256_file(full)))
            elif os.path.isdir(full):
                sid = entry
                for dirpath, _, filenames in os.walk(full):
                    for fn in sorted(filenames):
                        if fn in (".DS_Store", "input_events.jsonl"):
                            continue
                        fp = os.path.join(dirpath, fn)
                        rel = os.path.relpath(fp, full).replace(os.sep, "/")
                        per_scenario.setdefault(sid, []).append((rel, sha256_file(fp)))

    out: dict[str, str] = {}
    for sid, items in sorted(per_scenario.items()):
        h = hashlib.sha256()
        for rel, digest in sorted(items):
            h.update(f"{rel}\0{digest}\n".encode("utf-8"))
        out[sid] = h.hexdigest()
    return out


def sync_from_previous_session(
    *,
    prev_behaviors_path: str,
    curr_behaviors_path: str,
    prev_capture_dir: str | None = None,
    curr_capture_dir: str | None = None,
    prev_map_path: str | None = None,
    curr_map_path: str | None = None,
) -> dict[str, Any]:
    """
    Compare a previous session's source captures and behavior list against the
    new session's source captures and behavior list:
      - Requires valid existing capture directories whenever carrying verdicts or passing capture paths.
      - Unchanged scenarios & behaviors keep their prior `implemented` verdicts.
      - Changed or newly added scenarios/behaviors reset to `pending` and clear stale `app_observation`
        and `carried_from_session`.
      - App-only `divergences` from `prev_map_path` are persisted (into `curr_map_path` when it exists,
        AND into `<curr_session_dir>/carried_divergences.json` so a subsequent `exploration_map.py init`
        automatically imports them) and flagged whenever an edited or newly added behavior touches a
        diverged scenario.
    """
    if not os.path.isfile(prev_behaviors_path):
        raise FileNotFoundError(f"Previous behaviors file not found: {prev_behaviors_path}")

    if prev_capture_dir is not None or curr_capture_dir is not None:
        if not prev_capture_dir or not os.path.isdir(prev_capture_dir):
            raise FileNotFoundError(f"Previous capture directory does not exist: {prev_capture_dir}")
        if not curr_capture_dir or not os.path.isdir(curr_capture_dir):
            raise FileNotFoundError(f"Current capture directory does not exist: {curr_capture_dir}")

    prev_b_data = load_json(prev_behaviors_path)
    curr_b_data = load_json(curr_behaviors_path) if os.path.isfile(curr_behaviors_path) else init_behaviors_file(curr_behaviors_path)

    prev_cap_fp = compute_scenario_capture_fingerprints(prev_capture_dir) if prev_capture_dir else {}
    curr_cap_fp = compute_scenario_capture_fingerprints(curr_capture_dir) if curr_capture_dir else {}

    has_capture_comparison = bool(prev_capture_dir and curr_capture_dir)
    if has_capture_comparison and (not prev_cap_fp or not curr_cap_fp):
        if (prev_b_data.get("behaviors") or []) or (curr_b_data.get("behaviors") or []):
            raise ValueError(
                "Capture directories contain zero scenario fingerprints; refusing to carry verdicts without capture evidence."
            )

    changed_scenarios: set[str] = set()
    unchanged_scenarios: set[str] = set()
    all_sids = set(prev_cap_fp) | set(curr_cap_fp)
    for sid in sorted(all_sids):
        if sid in prev_cap_fp and sid in curr_cap_fp and prev_cap_fp[sid] == curr_cap_fp[sid]:
            unchanged_scenarios.add(sid)
        else:
            changed_scenarios.add(sid)

    prev_by_id = {
        str(b["behavior_id"]): b
        for b in (prev_b_data.get("behaviors") or [])
        if isinstance(b, dict) and b.get("behavior_id")
    }
    curr_by_id = {
        str(b["behavior_id"]): b
        for b in (curr_b_data.get("behaviors") or [])
        if isinstance(b, dict) and b.get("behavior_id")
    }

    carried_behaviors: list[str] = []
    reopened_behaviors: list[str] = []
    added_behaviors: list[str] = []
    removed_behaviors = sorted(set(prev_by_id) - set(curr_by_id))

    now = utc_now_iso()
    prev_session_name = os.path.basename(os.path.dirname(os.path.abspath(prev_behaviors_path)))

    for bid, curr_b in curr_by_id.items():
        if bid not in prev_by_id:
            curr_b["status"] = "pending"
            curr_b["verdict_note"] = ""
            curr_b["judges"] = []
            curr_b["app_observation"] = None
            curr_b.pop("carried_from_session", None)
            curr_b.pop("review_state", None)
            added_behaviors.append(bid)
            continue

        prev_b = prev_by_id[bid]
        sid = str(curr_b.get("scenario_id") or "")
        prev_fp = str((prev_b.get("source_evidence") or {}).get("fingerprint") or "")
        curr_fp = str((curr_b.get("source_evidence") or {}).get("fingerprint") or "")

        scenario_verified_unchanged = has_capture_comparison and (
            sid in unchanged_scenarios or sid.replace("_", "-") in unchanged_scenarios
        )
        behavior_changed = bool(prev_fp and curr_fp and prev_fp != curr_fp) or (
            curr_b.get("then_source") != prev_b.get("then_source")
            or curr_b.get("when") != prev_b.get("when")
            or curr_b.get("given") != prev_b.get("given")
        )

        if scenario_verified_unchanged and not behavior_changed and prev_b.get("status") == "implemented":
            curr_b["status"] = "implemented"
            curr_b["verdict_note"] = prev_b.get("verdict_note") or "Carried over unchanged from previous session."
            curr_b["judges"] = list(prev_b.get("judges") or [])
            curr_b["app_observation"] = prev_b.get("app_observation")
            curr_b["carried_from_session"] = prev_session_name
            curr_b["updated_at"] = now
            carried_behaviors.append(bid)
        else:
            curr_b["status"] = "pending"
            curr_b["verdict_note"] = ""
            curr_b["judges"] = []
            curr_b["app_observation"] = None
            curr_b.pop("carried_from_session", None)
            curr_b.pop("review_state", None)
            curr_b["updated_at"] = now
            reopened_behaviors.append(bid)

    curr_b_data["updated_at"] = now
    save_json(curr_behaviors_path, curr_b_data)

    carried_divergences: list[dict[str, Any]] = []
    overlapping_divergences: list[dict[str, Any]] = []
    if prev_map_path and os.path.isfile(prev_map_path):
        prev_map = load_json(prev_map_path)
        prev_divs = [d for d in (prev_map.get("divergences") or []) if isinstance(d, dict)]
        carried_divergences = list(prev_divs)
        touched_scenarios = (
            changed_scenarios
            | {str(curr_by_id[b].get("scenario_id") or "") for b in reopened_behaviors if b in curr_by_id}
            | {str(curr_by_id[b].get("scenario_id") or "") for b in added_behaviors if b in curr_by_id}
        )
        for div in prev_divs:
            if str(div.get("scenario_id") or "") in touched_scenarios:
                overlapping_divergences.append(div)

        if prev_divs:
            curr_anchor_dir = os.path.dirname(os.path.abspath(curr_map_path or curr_behaviors_path))
            staged_divs_path = os.path.join(curr_anchor_dir, "carried_divergences.json")
            save_json(
                staged_divs_path,
                {
                    "previous_session": prev_session_name,
                    "saved_at": now,
                    "divergences": prev_divs,
                },
            )

        if curr_map_path and os.path.isfile(curr_map_path):
            curr_map = load_json(curr_map_path)
            if prev_divs:
                existing_divs = {
                    str(d.get("divergence_id")): d
                    for d in (curr_map.get("divergences") or [])
                    if isinstance(d, dict) and d.get("divergence_id")
                }
                for div in prev_divs:
                    did = str(div.get("divergence_id") or "")
                    if did and did not in existing_divs:
                        existing_divs[did] = div
                curr_map["divergences"] = list(existing_divs.values())
                save_json(curr_map_path, curr_map)
            aggregate_pair_verdict_onto_map(curr_map_path, curr_behaviors_path)

    return {
        "previous_session": prev_session_name,
        "changed_scenarios": sorted(changed_scenarios),
        "unchanged_scenarios": sorted(unchanged_scenarios),
        "carried_implemented_behaviors": sorted(carried_behaviors),
        "reopened_behaviors": sorted(reopened_behaviors),
        "added_behaviors": sorted(added_behaviors),
        "removed_behaviors": removed_behaviors,
        "carried_divergences_count": len(carried_divergences),
        "divergences_on_changed_scenarios": overlapping_divergences,
    }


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
    """
    Record an intentional app-only fix on `exploration_map.json` so subsequent
    prototype syncs preserve it and surface it for back-porting to the prototype.
    """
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

    # Check if already wired on an exploration step.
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


def _resolve_behaviors_path(args: argparse.Namespace) -> str:
    if getattr(args, "behaviors", None):
        return os.path.abspath(args.behaviors)
    return os.path.abspath(os.path.join(args.session_dir, "behaviors.json"))


def cmd_init_behaviors(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    payload = init_behaviors_file(
        path,
        source_label=args.source_label,
        app_label=args.app_label,
        force_reset=args.force_reset,
    )
    print(json.dumps({"behaviors_path": path, **payload}, indent=2))
    return 0


def cmd_upsert_behavior(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    frames = [f.strip() for f in (args.source_frames or "").split(",") if f.strip()]
    entry = upsert_behavior(
        path,
        behavior_id=args.behavior_id,
        scenario_id=args.scenario_id,
        pair_id=args.pair_id,
        origin=args.origin,
        aspect=args.aspect,
        title=args.title,
        given=args.given,
        when=args.when,
        then_source=args.then_source,
        source_frames=frames,
        motion_summary=args.motion_summary,
        source_fingerprint=args.source_fingerprint,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_record_app_obs(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    frames = [f.strip() for f in (args.app_frames or "").split(",") if f.strip()]
    entry = record_app_observation(
        path,
        behavior_id=args.behavior_id,
        then_app=args.then_app,
        app_frames=frames,
        observer_id=args.observer_id,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_record_verdict(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    judges = json.loads(args.judges_json) if args.judges_json else None
    entry = record_behavior_verdict(
        path,
        behavior_id=args.behavior_id,
        status=args.status,
        verdict_note=args.note,
        judges=judges,
        _internal_verified_reconcile=False,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_summarize(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    summary = summarize_behaviors(path)
    if summary is None:
        print(json.dumps({"present": False, "behaviors_path": path}, indent=2))
        return 0
    print(json.dumps({"present": True, "behaviors_path": path, **summary}, indent=2))
    return 0


def cmd_sync_diff(args: argparse.Namespace) -> int:
    res = sync_from_previous_session(
        prev_behaviors_path=args.prev_behaviors,
        curr_behaviors_path=args.curr_behaviors,
        prev_capture_dir=args.prev_captures,
        curr_capture_dir=args.curr_captures,
        prev_map_path=args.prev_map,
        curr_map_path=args.curr_map,
    )
    print(json.dumps(res, indent=2))
    return 0


def cmd_record_div(args: argparse.Namespace) -> int:
    files = [f.strip() for f in (args.changed_files or "").split(",") if f.strip()]
    entry = record_divergence(
        args.map,
        divergence_id=args.divergence_id,
        scenario_id=args.scenario_id,
        summary=args.summary,
        rationale=args.rationale,
        backport_suggestion=args.backport_suggestion,
        path_id=args.path_id,
        defect_id=args.defect_id,
        changed_files=files,
    )
    print(json.dumps(entry, indent=2))
    return 0


def cmd_list_div(args: argparse.Namespace) -> int:
    data = load_json(args.map)
    divs = [d for d in (data.get("divergences") or []) if isinstance(d, dict)]
    if args.scenario_id:
        divs = [d for d in divs if d.get("scenario_id") == args.scenario_id]
    print(json.dumps({"count": len(divs), "divergences": divs}, indent=2))
    return 0


def cmd_upsert_unmatched(args: argparse.Namespace) -> int:
    entry = upsert_unmatched_interaction(
        args.map,
        pair_id=args.pair_id,
        scenario_id=args.scenario_id,
        description=args.description,
        source_action=args.source_action,
        reason=args.reason,
    )
    print(json.dumps(entry, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage observed behaviors, interaction pairs, re-sync diffs, and app-only divergences."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ib = sub.add_parser("init-behaviors", help="Initialize <session_dir>/behaviors.json (idempotent unless --force-reset).")
    p_ib.add_argument("--session-dir", default=".")
    p_ib.add_argument("--behaviors", default=None)
    p_ib.add_argument("--source-label", default="wireframe")
    p_ib.add_argument("--app-label", default="app")
    p_ib.add_argument("--force-reset", action="store_true", help="Reset an existing behaviors.json to an empty list.")
    p_ib.set_defaults(func=cmd_init_behaviors)

    p_ub = sub.add_parser("upsert-behavior", help="Add or update an observed behavior from the source prototype.")
    p_ub.add_argument("--session-dir", default=".")
    p_ub.add_argument("--behaviors", default=None)
    p_ub.add_argument("--behavior-id", required=True)
    p_ub.add_argument("--scenario-id", required=True)
    p_ub.add_argument("--pair-id", default=None)
    p_ub.add_argument("--origin", choices=list(VALID_BEHAVIOR_ORIGINS), default="recorded_operation")
    p_ub.add_argument("--aspect", choices=list(VALID_BEHAVIOR_ASPECTS), default="composite")
    p_ub.add_argument("--title", required=True)
    p_ub.add_argument("--given", required=True)
    p_ub.add_argument("--when", required=True)
    p_ub.add_argument("--then-source", required=True)
    p_ub.add_argument("--source-frames", default="", help="Comma-separated image filenames or paths.")
    p_ub.add_argument("--motion-summary", default="")
    p_ub.add_argument("--source-fingerprint", default="")
    p_ub.set_defaults(func=cmd_upsert_behavior)

    p_obs = sub.add_parser("record-app-observation", help="Record blind app behavior observation.")
    p_obs.add_argument("--session-dir", default=".")
    p_obs.add_argument("--behaviors", default=None)
    p_obs.add_argument("--behavior-id", required=True)
    p_obs.add_argument("--then-app", required=True)
    p_obs.add_argument("--app-frames", default="")
    p_obs.add_argument("--observer-id", default="blind-app-observer")
    p_obs.set_defaults(func=cmd_record_app_obs)

    p_ver = sub.add_parser("record-verdict", help="Record non-completing behavior status (pending, missing, unresolved).")
    p_ver.add_argument("--session-dir", default=".")
    p_ver.add_argument("--behaviors", default=None)
    p_ver.add_argument("--behavior-id", required=True)
    p_ver.add_argument("--status", choices=list(CLI_MUTABLE_BEHAVIOR_STATUSES), required=True)
    p_ver.add_argument("--note", default="")
    p_ver.add_argument("--judges-json", default=None)
    p_ver.set_defaults(func=cmd_record_verdict)

    p_sum = sub.add_parser("summarize", help="Print JSON summary of observed behaviors and judge agreement.")
    p_sum.add_argument("--session-dir", default=".")
    p_sum.add_argument("--behaviors", default=None)
    p_sum.set_defaults(func=cmd_summarize)

    p_sync = sub.add_parser("sync-diff", help="Diff new source captures/behaviors against a previous session.")
    p_sync.add_argument("--prev-behaviors", required=True)
    p_sync.add_argument("--curr-behaviors", required=True)
    p_sync.add_argument("--prev-captures", default=None)
    p_sync.add_argument("--curr-captures", default=None)
    p_sync.add_argument("--prev-map", default=None)
    p_sync.add_argument("--curr-map", default=None)
    p_sync.set_defaults(func=cmd_sync_diff)

    p_div = sub.add_parser("record-divergence", help="Record an intentional app-only fix and prototype back-port item.")
    p_div.add_argument("--map", required=True)
    p_div.add_argument("--divergence-id", required=True)
    p_div.add_argument("--scenario-id", required=True)
    p_div.add_argument("--summary", required=True)
    p_div.add_argument("--rationale", default="")
    p_div.add_argument("--backport-suggestion", default="")
    p_div.add_argument("--path-id", default="")
    p_div.add_argument("--defect-id", default="")
    p_div.add_argument("--changed-files", default="")
    p_div.set_defaults(func=cmd_record_div)

    p_ldiv = sub.add_parser("list-divergences", help="List recorded app-only divergences.")
    p_ldiv.add_argument("--map", required=True)
    p_ldiv.add_argument("--scenario-id", default="")
    p_ldiv.set_defaults(func=cmd_list_div)

    p_unm = sub.add_parser("upsert-unmatched", help="Record an unmatched source interaction on exploration_map.json.")
    p_unm.add_argument("--map", required=True)
    p_unm.add_argument("--pair-id", required=True)
    p_unm.add_argument("--scenario-id", required=True)
    p_unm.add_argument("--description", required=True)
    p_unm.add_argument("--source-action", required=True)
    p_unm.add_argument("--reason", default="Not yet implemented in the target app.")
    p_unm.set_defaults(func=cmd_upsert_unmatched)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
