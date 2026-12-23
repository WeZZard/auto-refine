"""Observed behavior ledger (`<session_dir>/behaviors.json`) — single BDD source of truth."""

from __future__ import annotations

import json
import os
from typing import Any

from _autorefine.common import (
    is_real_image_file,
    load_json,
    save_json,
    sha256_file,
    sha256_text,
    utc_now_iso,
    validate_image_reference,
    validate_slug,
)
from _autorefine.ledger.plain_language import validate_plain_behavior_text

BEHAVIORS_SCHEMA_VERSION = 2
VALID_BEHAVIOR_STATUSES = ("pending", "under_review", "implemented", "missing", "unresolved")
CLI_MUTABLE_BEHAVIOR_STATUSES = ("pending", "missing", "unresolved")


def _resolve_frame_digests(
    frames: list[str],
    anchor_dir: str,
    *,
    require_existing: bool,
    field_name: str,
) -> list[str]:
    digests: list[str] = []
    for ref in frames:
        resolved: str | None = None
        for cand in (ref, os.path.join(anchor_dir, ref)):
            if os.path.isfile(cand):
                if not is_real_image_file(cand):
                    raise ValueError(f"{field_name} '{ref}' is not a valid raster image file.")
                resolved = cand
                break
        if resolved is None:
            if require_existing:
                raise ValueError(f"{field_name} '{ref}' does not exist on disk.")
            digests.append(f"ref:{ref}")
        else:
            digests.append(sha256_file(resolved))
    return digests


def init_behaviors_file(
    behaviors_path: str,
    *,
    force_reset: bool = False,
) -> dict[str, Any]:
    """Initialize `<session_dir>/behaviors.json` (idempotent unless `force_reset=True`)."""
    now = utc_now_iso()
    if os.path.isfile(behaviors_path) and not force_reset:
        existing = load_json(behaviors_path)
        if not isinstance(existing.get("behaviors"), list):
            raise ValueError(f"Malformed 'behaviors' field in {behaviors_path}")
        existing["schema_version"] = BEHAVIORS_SCHEMA_VERSION
        existing.setdefault("created_at", now)
        existing["updated_at"] = now
        save_json(behaviors_path, existing)
        return existing

    payload: dict[str, Any] = {
        "schema_version": BEHAVIORS_SCHEMA_VERSION,
        "created_at": now,
        "updated_at": now,
        "behaviors": [],
    }
    save_json(behaviors_path, payload)
    return payload


def upsert_behavior(
    behaviors_path: str,
    *,
    behavior_id: str,
    edge_id: str,
    title: str,
    given: str,
    when: str,
    then_source: str,
    environment: dict[str, Any] | None = None,
    dataset_id: str | None = None,
    source_frames: list[str] | None = None,
    motion_summary: str = "",
    source_fingerprint: str = "",
) -> dict[str, Any]:
    """Insert or update an observed BDD behavior grounded in an `exploration_map.json` edge."""
    bid = validate_slug(behavior_id, "behavior_id")
    eid = validate_slug(edge_id, "edge_id")
    env_dict = dict(environment or {})
    if not isinstance(environment, (dict, type(None))):
        raise ValueError("environment must be a JSON object when provided.")
    ds_id = str(dataset_id).strip() if dataset_id is not None and str(dataset_id).strip() else None

    clean_title = validate_plain_behavior_text(title, "title")
    clean_given = validate_plain_behavior_text(given, "given")
    clean_when = validate_plain_behavior_text(when, "when")
    clean_then = validate_plain_behavior_text(then_source, "then_source")
    clean_motion = validate_plain_behavior_text(motion_summary, "motion_summary", allow_empty=True)

    anchor = os.path.dirname(os.path.abspath(behaviors_path))
    validated_frames = [
        validate_image_reference(str(f), anchor_dir=anchor, field_name="source_frames")
        for f in (source_frames or [])
        if str(f).strip()
    ]
    if not validated_frames:
        raise ValueError("Behaviors require at least one image in source_frames.")

    data = load_json(behaviors_path) if os.path.isfile(behaviors_path) else init_behaviors_file(behaviors_path)
    behaviors: list[dict[str, Any]] = data.setdefault("behaviors", [])
    now = utc_now_iso()
    frame_sha256s = _resolve_frame_digests(
        validated_frames,
        anchor,
        require_existing=False,
        field_name="source_frames",
    )

    computed_fp = source_fingerprint.strip() or sha256_text(
        json.dumps(
            {
                "edge_id": eid,
                "environment": env_dict,
                "dataset_id": ds_id,
                "given": clean_given,
                "when": clean_when,
                "then_source": clean_then,
                "motion_summary": clean_motion,
                "frame_sha256s": frame_sha256s,
            },
            sort_keys=True,
        )
    )

    existing: dict[str, Any] | None = next(
        (item for item in behaviors if isinstance(item, dict) and item.get("behavior_id") == bid),
        None,
    )

    evidence = {
        "frames": validated_frames,
        "frame_sha256s": frame_sha256s,
        "motion_summary": clean_motion,
        "fingerprint": computed_fp,
    }

    if existing is None:
        entry: dict[str, Any] = {
            "behavior_id": bid,
            "edge_id": eid,
            "environment": env_dict,
            "dataset_id": ds_id,
            "title": clean_title,
            "given": clean_given,
            "when": clean_when,
            "then_source": clean_then,
            "source_evidence": evidence,
            "app_observation": None,
            "status": "pending",
            "verdict_note": "",
            "annotations": [],
            "judges": [],
            "created_at": now,
            "updated_at": now,
        }
        behaviors.append(entry)
    else:
        prev_fp = str((existing.get("source_evidence") or {}).get("fingerprint") or "")
        existing.update(
            {
                "edge_id": eid,
                "environment": env_dict,
                "dataset_id": ds_id,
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
            existing.pop("review_state", None)
            existing["judges"] = []
            existing["annotations"] = []
            existing["verdict_note"] = ""
        entry = existing

    data["schema_version"] = BEHAVIORS_SCHEMA_VERSION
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
    """Record what a blind observer saw on the destination product for `behavior_id`."""
    bid = validate_slug(behavior_id, "behavior_id")
    clean_then_app = validate_plain_behavior_text(then_app, "then_app")
    anchor = os.path.dirname(os.path.abspath(behaviors_path))
    validated_frames = [
        validate_image_reference(str(f), anchor_dir=anchor, field_name="app_frames")
        for f in (app_frames or [])
        if str(f).strip()
    ]
    if not validated_frames:
        raise ValueError("record_app_observation requires at least one verified image in app_frames.")
    frame_sha256s = _resolve_frame_digests(
        validated_frames,
        anchor,
        require_existing=True,
        field_name="app_frames",
    )
    data = load_json(behaviors_path)
    now = utc_now_iso()

    for item in data.get("behaviors") or []:
        if isinstance(item, dict) and item.get("behavior_id") == bid:
            item["app_observation"] = {
                "then_app": clean_then_app,
                "frames": validated_frames,
                "frame_sha256s": frame_sha256s,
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
    annotations: list[dict[str, Any]] | None = None,
    review_state: dict[str, Any] | None = None,
    clear_app_observation: bool = False,
    _internal_verified_reconcile: bool = False,
) -> dict[str, Any]:
    """Record judge verdict for `behavior_id`, guarding `implemented`/`under_review` behind verified reconcile."""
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
            if clear_app_observation:
                item["app_observation"] = None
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
            if annotations is not None:
                item["annotations"] = [a for a in annotations if isinstance(a, dict)]
            if review_state is not None:
                item["review_state"] = review_state
            item["updated_at"] = now
            data["updated_at"] = now
            save_json(behaviors_path, data)
            return item

    raise KeyError(f"Unknown behavior_id '{bid}' in {behaviors_path}")


def summarize_behaviors(behaviors_path: str) -> dict[str, Any] | None:
    """Summarize behavior implementation progress and two-judge agreement rate."""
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
    missing_list: list[dict[str, Any]] = []
    judged_pairs = 0
    initial_agreements = 0

    for b in behaviors:
        st = str(b.get("status") or "pending").lower()
        counts[st] += 1
        if st != "implemented":
            missing_list.append(
                {
                    "behavior_id": str(b.get("behavior_id") or ""),
                    "edge_id": str(b.get("edge_id") or ""),
                    "title": str(b.get("title") or ""),
                    "given": str(b.get("given") or ""),
                    "when": str(b.get("when") or ""),
                    "then_source": str(b.get("then_source") or ""),
                    "environment": dict(b.get("environment") or {}),
                    "dataset_id": b.get("dataset_id"),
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
    return {
        "schema_version": int(data.get("schema_version") or BEHAVIORS_SCHEMA_VERSION),
        "total": total,
        "by_status": counts,
        "implemented_count": counts["implemented"],
        "remaining_count": total - counts["implemented"],
        "all_implemented": total > 0 and counts["implemented"] == total,
        "missing_behaviors": missing_list,
        "judge_agreement": {
            "judged_with_two_judges": judged_pairs,
            "initial_agreements": initial_agreements,
            "agreement_rate": round(initial_agreements / judged_pairs, 4) if judged_pairs > 0 else None,
        },
    }
