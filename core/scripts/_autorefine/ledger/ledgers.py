"""Plain-language validation, behaviors.json ledger, and defects.json ledger (Layer 1)."""

from __future__ import annotations

import json
import os
import re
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

QUOTED_SPAN_RE = re.compile(r'"[^"\n]{1,120}"|\'[^\'\n]{1,120}\'|\u201c[^\u201d\n]{1,120}\u201d')
_PLAIN_TEXT_LEAKS = (
    (re.compile(r"<\s*/?\s*(?:div|span|button|input|select|textarea|dialog|aside|section|header|footer|nav|main|form|ul|ol|li|table|tr|td|th|svg|canvas|a|p|h[1-6]|img|iframe)\b[^>]*>", re.I), "HTML tag"),
    (re.compile(r"\[(?:data-[a-z0-9_-]+|aria-[a-z0-9_-]+|role|type|class|id|name|href|src)\s*(?:[~|^$*]?=|\])", re.I), "CSS attribute selector"),
    (re.compile(r"\b(?:div|span|button|input|dialog|aside|section|header|footer|nav|main|form|li|ul|tr|td|a|p|img)[.#][a-zA-Z_][a-zA-Z0-9_-]*"), "DOM tag selector"),
    (re.compile(r"\b(?:document\.querySelector|getElementById|getElementsByClassName|classList\.)\b"), "DOM API call"),
)
UNQUOTED_SELECTOR_RE = re.compile(r"(?:^|[\s(])(?:\.[a-zA-Z_][a-zA-Z0-9_-]{1,}|#[a-zA-Z_][a-zA-Z0-9_-]{1,})\b")

BEHAVIORS_SCHEMA_VERSION = 2
VALID_BEHAVIOR_STATUSES = ("pending", "under_review", "implemented", "missing", "unresolved")
CLI_MUTABLE_BEHAVIOR_STATUSES = ("pending", "missing", "unresolved")
DEFECTS_SCHEMA_VERSION = 1
VALID_DEFECT_CATEGORIES = ("static", "motion")
VALID_DEFECT_SEVERITIES = ("high", "medium", "low")
VALID_DEFECT_STATUSES = ("open", "fixed", "deferred")
VALID_ANNOTATION_SIDES = ("both", "before", "after")
VALID_ANNOTATION_SOURCES = ("audit", "diff")


def validate_plain_behavior_text(text: str, field_name: str, *, allow_empty: bool = False) -> str:
    """Ensure behavior statements describe user-visible behavior rather than DOM/CSS syntax."""
    if not (cleaned := (text or "").strip()):
        if allow_empty:
            return ""
        raise ValueError(f"'{field_name}' must be a non-empty plain-language statement.")
    for pattern, label in _PLAIN_TEXT_LEAKS:
        if match := pattern.search(cleaned):
            raise ValueError(f"'{field_name}' contains implementation {label} '{match.group(0).strip()}'; describe what a person sees and does instead of DOM/CSS selectors.")
    if sel_match := UNQUOTED_SELECTOR_RE.search(QUOTED_SPAN_RE.sub(" ", cleaned)):
        raise ValueError(f"'{field_name}' contains unquoted CSS selector '{sel_match.group(0).strip()}'; describe user-visible controls in plain language (or quote literal visible UI copy such as \"#general\").")
    return cleaned


def _init_ledger_file(path: str, items_key: str, schema_version: int, *, force_reset: bool = False, overwrite_version: bool = False) -> dict[str, Any]:
    now = utc_now_iso()
    if os.path.isfile(path) and not force_reset:
        existing = load_json(path)
        if not isinstance(existing.get(items_key), list):
            raise ValueError(f"Malformed '{items_key}' field in {path}")
        existing["schema_version"] = schema_version if overwrite_version else existing.get("schema_version", schema_version)
        existing.setdefault("created_at", now)
        existing["updated_at"] = now
        save_json(path, existing)
        return existing
    payload: dict[str, Any] = {"schema_version": schema_version, "created_at": now, "updated_at": now, items_key: []}
    save_json(path, payload)
    return payload


def _load_or_init_ledger(path: str, items_key: str, schema_version: int, *, overwrite_version: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = load_json(path) if os.path.isfile(path) else _init_ledger_file(path, items_key, schema_version, overwrite_version=overwrite_version)
    return data, data.setdefault(items_key, [])


def _find_entry(items: list[Any], id_key: str, item_id: str) -> dict[str, Any] | None:
    return next((item for item in items if isinstance(item, dict) and item.get(id_key) == item_id), None)


def _require_entry(items: list[Any], id_key: str, item_id: str, path: str) -> dict[str, Any]:
    if (entry := _find_entry(items, id_key, item_id)) is None:
        raise KeyError(f"Unknown {id_key} '{item_id}' in {path}")
    return entry


def _clean_slug_list(values: list[str] | None, field_name: str) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        if (s := str(raw or "").strip()) and (slug := validate_slug(s, field_name)) not in out:
            out.append(slug)
    return out


def _validate_and_hash_frames(frames: list[str] | None, anchor_dir: str, *, field_name: str, require_existing: bool, empty_error: str) -> tuple[list[str], list[str]]:
    validated = [validate_image_reference(str(f), anchor_dir=anchor_dir, field_name=field_name) for f in (frames or []) if str(f).strip()]
    if not validated:
        raise ValueError(empty_error)
    digests: list[str] = []
    for ref in validated:
        resolved = next((c for c in (ref, os.path.join(anchor_dir, ref)) if os.path.isfile(c)), None)
        if resolved is None:
            if require_existing:
                raise ValueError(f"{field_name} '{ref}' does not exist on disk.")
            digests.append(f"ref:{ref}")
        elif not is_real_image_file(resolved):
            raise ValueError(f"{field_name} '{ref}' is not a valid raster image file.")
        else:
            digests.append(sha256_file(resolved))
    return validated, digests


def init_behaviors_file(behaviors_path: str, *, force_reset: bool = False) -> dict[str, Any]:
    """Initialize `<session_dir>/behaviors.json` (idempotent unless `force_reset=True`)."""
    return _init_ledger_file(behaviors_path, "behaviors", BEHAVIORS_SCHEMA_VERSION, force_reset=force_reset, overwrite_version=True)


def upsert_behavior(
    behaviors_path: str, *, behavior_id: str, edge_id: str, title: str, given: str, when: str, then_source: str,
    environment: dict[str, Any] | None = None, dataset_id: str | None = None, source_frames: list[str] | None = None,
    motion_summary: str = "", source_fingerprint: str = "",
) -> dict[str, Any]:
    """Insert or update an observed BDD behavior grounded in an `exploration_map.json` edge."""
    bid, eid = validate_slug(behavior_id, "behavior_id"), validate_slug(edge_id, "edge_id")
    if environment is not None and not isinstance(environment, dict):
        raise ValueError("environment must be a JSON object when provided.")
    env_dict = dict(environment or {})
    ds_id = str(dataset_id).strip() if dataset_id is not None and str(dataset_id).strip() else None

    clean_title = validate_plain_behavior_text(title, "title")
    clean_given, clean_when, clean_then = validate_plain_behavior_text(given, "given"), validate_plain_behavior_text(when, "when"), validate_plain_behavior_text(then_source, "then_source")
    clean_motion = validate_plain_behavior_text(motion_summary, "motion_summary", allow_empty=True)

    anchor = os.path.dirname(os.path.abspath(behaviors_path))
    validated_frames, frame_sha256s = _validate_and_hash_frames(
        source_frames, anchor, field_name="source_frames", require_existing=False, empty_error="Behaviors require at least one image in source_frames.",
    )
    computed_fp = source_fingerprint.strip() or sha256_text(json.dumps({
        "edge_id": eid, "environment": env_dict, "dataset_id": ds_id,
        "given": clean_given, "when": clean_when, "then_source": clean_then, "motion_summary": clean_motion, "frame_sha256s": frame_sha256s,
    }, sort_keys=True))
    evidence = {"frames": validated_frames, "frame_sha256s": frame_sha256s, "motion_summary": clean_motion, "fingerprint": computed_fp}

    data, behaviors = _load_or_init_ledger(behaviors_path, "behaviors", BEHAVIORS_SCHEMA_VERSION, overwrite_version=True)
    now = utc_now_iso()
    if (entry := _find_entry(behaviors, "behavior_id", bid)) is None:
        entry = {"behavior_id": bid, "app_observation": None, "status": "pending", "verdict_note": "", "annotations": [], "judges": [], "created_at": now}
        behaviors.append(entry)
    elif (prev_fp := str((entry.get("source_evidence") or {}).get("fingerprint") or "")) and prev_fp != computed_fp:
        entry.update({"status": "pending", "app_observation": None, "judges": [], "annotations": [], "verdict_note": ""})
        entry.pop("review_state", None)

    entry.update({
        "edge_id": eid, "environment": env_dict, "dataset_id": ds_id, "title": clean_title,
        "given": clean_given, "when": clean_when, "then_source": clean_then, "source_evidence": evidence, "updated_at": now,
    })
    data["schema_version"], data["updated_at"] = BEHAVIORS_SCHEMA_VERSION, now
    save_json(behaviors_path, data)
    return entry


def record_app_observation(
    behaviors_path: str, *, behavior_id: str, then_app: str, app_frames: list[str] | None = None, observer_id: str = "blind-app-observer",
) -> dict[str, Any]:
    """Record what a blind observer saw on the destination product for `behavior_id`."""
    bid = validate_slug(behavior_id, "behavior_id")
    clean_then_app = validate_plain_behavior_text(then_app, "then_app")
    anchor = os.path.dirname(os.path.abspath(behaviors_path))
    validated_frames, frame_sha256s = _validate_and_hash_frames(
        app_frames, anchor, field_name="app_frames", require_existing=True, empty_error="record_app_observation requires at least one verified image in app_frames.",
    )
    data = load_json(behaviors_path)
    item = _require_entry(data.get("behaviors") or [], "behavior_id", bid, behaviors_path)
    now = utc_now_iso()
    item["app_observation"] = {
        "then_app": clean_then_app, "frames": validated_frames, "frame_sha256s": frame_sha256s,
        "observer_id": observer_id.strip() or "blind-app-observer", "observed_at": now,
    }
    item["updated_at"] = data["updated_at"] = now
    save_json(behaviors_path, data)
    return item


def record_behavior_verdict(
    behaviors_path: str, *, behavior_id: str, status: str, verdict_note: str = "", judges: list[dict[str, Any]] | None = None,
    annotations: list[dict[str, Any]] | None = None, review_state: dict[str, Any] | None = None,
    clear_app_observation: bool = False, _internal_verified_reconcile: bool = False,
) -> dict[str, Any]:
    """Record judge verdict for `behavior_id`, guarding `implemented`/`under_review` behind verified reconcile."""
    bid = validate_slug(behavior_id, "behavior_id")
    if (st := status.strip().lower()) not in VALID_BEHAVIOR_STATUSES:
        raise ValueError(f"status '{status}' must be one of {VALID_BEHAVIOR_STATUSES}")
    if st in ("implemented", "under_review") and not _internal_verified_reconcile:
        raise ValueError(
            f"Direct mutation to status='{st}' is forbidden; run pair_audit_jobs.py reconcile "
            "after a prepared job, blind app observation, and two independent judges."
        )

    data = load_json(behaviors_path)
    item = _require_entry(data.get("behaviors") or [], "behavior_id", bid, behaviors_path)
    now = utc_now_iso()
    item["status"], item["verdict_note"] = st, verdict_note.strip()
    if clear_app_observation:
        item["app_observation"] = None
    if judges is not None:
        item["judges"] = [
            {"judge_id": str(j.get("judge_id") or "").strip(), "verdict": str(j.get("verdict") or "").strip().lower(), "note": str(j.get("note") or "").strip()}
            for j in judges if isinstance(j, dict)
        ]
    if annotations is not None:
        item["annotations"] = [a for a in annotations if isinstance(a, dict)]
    if review_state is not None:
        item["review_state"] = review_state
    item["updated_at"] = data["updated_at"] = now
    save_json(behaviors_path, data)
    return item


def summarize_behaviors(behaviors_path: str) -> dict[str, Any] | None:
    """Summarize behavior implementation progress and two-judge agreement rate."""
    if not os.path.isfile(behaviors_path):
        return None
    data = load_json(behaviors_path)
    if not isinstance(raw_list := data.get("behaviors"), list):
        raise ValueError(f"Malformed behaviors.json at {behaviors_path}: 'behaviors' must be a list.")

    counts = {k: 0 for k in VALID_BEHAVIOR_STATUSES}
    missing_list: list[dict[str, Any]] = []
    judged_pairs = initial_agreements = 0
    for idx, b in enumerate(raw_list):
        if not isinstance(b, dict) or not str(b.get("behavior_id") or "").strip():
            raise ValueError(f"Malformed behavior entry at index {idx} in {behaviors_path}.")
        if (st := str(b.get("status") or "pending").lower()) not in VALID_BEHAVIOR_STATUSES:
            raise ValueError(f"Invalid status '{st}' on behavior '{b.get('behavior_id')}' in {behaviors_path}.")
        counts[st] += 1
        if st != "implemented":
            missing_list.append({
                "behavior_id": str(b.get("behavior_id") or ""), "edge_id": str(b.get("edge_id") or ""),
                "title": str(b.get("title") or ""), "given": str(b.get("given") or ""), "when": str(b.get("when") or ""),
                "then_source": str(b.get("then_source") or ""), "environment": dict(b.get("environment") or {}),
                "dataset_id": b.get("dataset_id"), "status": st, "verdict_note": str(b.get("verdict_note") or ""),
            })
        judges = [j for j in (b.get("judges") or []) if isinstance(j, dict) and j.get("verdict")]
        if len(judges) >= 2:
            judged_pairs += 1
            if str(judges[0].get("verdict")).lower() == str(judges[1].get("verdict")).lower():
                initial_agreements += 1

    total = len(raw_list)
    return {
        "schema_version": int(data.get("schema_version") or BEHAVIORS_SCHEMA_VERSION), "total": total, "by_status": counts,
        "implemented_count": counts["implemented"], "remaining_count": total - counts["implemented"],
        "all_implemented": total > 0 and counts["implemented"] == total, "missing_behaviors": missing_list,
        "judge_agreement": {"judged_with_two_judges": judged_pairs, "initial_agreements": initial_agreements, "agreement_rate": round(initial_agreements / judged_pairs, 4) if judged_pairs > 0 else None},
    }


def normalize_annotations(raw_annotations: list[dict[str, Any]] | None, *, default_side: str = "both") -> list[dict[str, Any]]:
    """Normalize highlight bounding boxes to clamped `[0.0, 1.0]` coordinates."""
    if not raw_annotations:
        return []
    fallback_side = default_side if default_side in VALID_ANNOTATION_SIDES else "both"
    normalized: list[dict[str, Any]] = []
    for raw in raw_annotations:
        if not isinstance(raw, dict):
            continue
        try:
            x, y, w, h = (float(raw.get(k, 0.0)) for k in ("x", "y", "w", "h"))
        except (TypeError, ValueError):
            continue
        x, y = max(0.0, min(0.99, x)), max(0.0, min(0.99, y))
        side, source = str(raw.get("side") or fallback_side).strip().lower(), str(raw.get("source") or "audit").strip().lower()
        entry: dict[str, Any] = {
            "x": round(x, 4), "y": round(y, 4), "w": round(max(0.01, min(1.0 - x, w)), 4), "h": round(max(0.01, min(1.0 - y, h)), 4),
            "label": str(raw.get("label") or "").strip(), "side": side if side in VALID_ANNOTATION_SIDES else fallback_side,
            "source": source if source in VALID_ANNOTATION_SOURCES else "audit",
        }
        if note := str(raw.get("note") or "").strip():
            entry["note"] = note
        normalized.append(entry)
    return normalized


def validate_defect_status_transition(defect_obj: dict[str, Any]) -> None:
    """Enforce that a `fixed` defect includes verified `after.frame` or `after.video` evidence."""
    if str(defect_obj.get("status") or "open").strip().lower() != "fixed":
        return
    after_obj = defect_obj.get("after")
    if not (isinstance(after_obj, dict) and any(bool(str(after_obj.get(k) or "").strip()) for k in ("frame", "video"))):
        raise ValueError(f"Defect '{defect_obj.get('defect_id') or '<unknown>'}' cannot transition to status='fixed' without verified after.frame or after.video evidence.")


def init_defects_file(defects_path: str, *, force_reset: bool = False) -> dict[str, Any]:
    """Initialize `<session_dir>/defects.json` (idempotent unless `force_reset=True`)."""
    return _init_ledger_file(defects_path, "defects", DEFECTS_SCHEMA_VERSION, force_reset=force_reset)


def _merge_defect_side(
    existing: dict[str, Any] | None, *, frame: str | None, video: str | None, start: float | None,
    end: float | None, run_dir: str | None, note: str | None, annotations: list[dict[str, Any]] | None,
    default_side: str, overwrite: bool,
) -> dict[str, Any]:
    side = dict(existing or {"frame": None, "video": None, "clip_start_sec": None, "clip_end_sec": None, "run_dir": "", "note": "", "annotations": []})
    for key, val in (("frame", frame), ("video", video), ("clip_start_sec", start), ("clip_end_sec", end), ("run_dir", run_dir), ("note", note.strip() if note is not None else None)):
        if val is not None and (overwrite or side.get(key) in (None, "")):
            side[key] = val
    if annotations is not None:
        side["annotations"] = normalize_annotations(annotations, default_side=default_side)
    return side


def record_defect(
    defects_path: str, *, defect_id: str, title: str | None = None, category: str | None = None,
    severity: str | None = None, status: str | None = None, node_ids: list[str] | None = None,
    edge_ids: list[str] | None = None, behavior_ids: list[str] | None = None, source_frame: str | None = None,
    source_note: str | None = None, before_frame: str | None = None, before_video: str | None = None,
    before_start: float | None = None, before_end: float | None = None, before_run: str | None = None,
    before_note: str | None = None, before_annotations: list[dict[str, Any]] | None = None,
    after_frame: str | None = None, after_video: str | None = None, after_start: float | None = None,
    after_end: float | None = None, after_run: str | None = None, after_note: str | None = None,
    after_annotations: list[dict[str, Any]] | None = None, annotations: list[dict[str, Any]] | None = None,
    what_changed: list[str] | None = None, fix_summary: str | None = None, changed_files: list[str] | None = None,
    round_id: str | None = None, wave: int | None = None, overwrite_before: bool = False,
) -> dict[str, Any]:
    """Create or update a defect entry in `<session_dir>/defects.json`."""
    did = validate_slug(defect_id, "defect_id")
    for val, valid, name in ((category, VALID_DEFECT_CATEGORIES, "category"), (severity, VALID_DEFECT_SEVERITIES, "severity"), (status, VALID_DEFECT_STATUSES, "status")):
        if val is not None and val not in valid:
            raise ValueError(f"Invalid {name} '{val}'; expected one of {valid}")

    data, defects = _load_or_init_ledger(defects_path, "defects", DEFECTS_SCHEMA_VERSION)
    existing = _find_entry(defects, "defect_id", did)
    now = utc_now_iso()
    if existing is None:
        if not (title and title.strip()):
            raise ValueError(f"Creating defect '{did}' requires --title.")
        cand: dict[str, Any] = {
            "defect_id": did, "title": title.strip(), "category": "static", "severity": "medium", "status": "open",
            "round_id": None, "wave": None, "node_ids": [], "edge_ids": [], "behavior_ids": [],
            "source_frame": None, "source_note": "", "before": {}, "after": {}, "what_changed": [], "fix_summary": "", "changed_files": [], "created_at": now,
        }
    else:
        cand = dict(existing)

    if title is not None and title.strip():
        cand["title"] = title.strip()
    if round_id is not None:
        cand["round_id"] = round_id.strip() or None
    if source_frame is not None:
        cand["source_frame"] = source_frame.strip() or None
    for key, val in (
        ("category", category), ("severity", severity), ("status", status), ("wave", wave),
        ("source_note", source_note.strip() if source_note is not None else None),
        ("fix_summary", fix_summary.strip() if fix_summary is not None else None),
        ("node_ids", _clean_slug_list(node_ids, "node_ids") if node_ids is not None else None),
        ("edge_ids", _clean_slug_list(edge_ids, "edge_ids") if edge_ids is not None else None),
        ("behavior_ids", _clean_slug_list(behavior_ids, "behavior_ids") if behavior_ids is not None else None),
        ("what_changed", [str(x).strip() for x in what_changed if str(x).strip()] if what_changed is not None else None),
        ("changed_files", [str(f).strip() for f in changed_files if str(f).strip()] if changed_files is not None else None),
    ):
        if val is not None:
            cand[key] = val
    if annotations is not None and (annotations or existing is not None):
        cand["annotations"] = normalize_annotations(annotations, default_side="both")

    cand["before"] = _merge_defect_side(
        existing.get("before") if existing else None, frame=before_frame, video=before_video, start=before_start,
        end=before_end, run_dir=before_run, note=before_note, annotations=before_annotations,
        default_side="before", overwrite=True if existing is None else overwrite_before,
    )
    cand["after"] = _merge_defect_side(
        existing.get("after") if existing else None, frame=after_frame, video=after_video, start=after_start,
        end=after_end, run_dir=after_run, note=after_note, annotations=after_annotations, default_side="after", overwrite=True,
    )
    cand["updated_at"] = now
    validate_defect_status_transition(cand)

    if existing is None:
        defects.append(cand)
        entry = cand
    else:
        existing.clear()
        existing.update(cand)
        entry = existing
    data["updated_at"] = now
    save_json(defects_path, data)
    return entry


def load_defects(defects_path: str) -> list[dict[str, Any]]:
    """Return validated list of defect dicts from `defects.json` (or `[]` if absent)."""
    if not os.path.isfile(defects_path):
        return []
    if not isinstance(raw := load_json(defects_path).get("defects"), list):
        raise ValueError(f"Malformed defects.json at {defects_path}: 'defects' must be a list.")
    return [d for d in raw if isinstance(d, dict)]


def summarize_defects(defects_path: str) -> dict[str, Any]:
    """Return defect counts by status and category plus open defect details."""
    defects = load_defects(defects_path)
    by_status, by_category = {k: 0 for k in VALID_DEFECT_STATUSES}, {k: 0 for k in VALID_DEFECT_CATEGORIES}
    open_items: list[dict[str, Any]] = []
    for d in defects:
        st, cat = str(d.get("status") or "open").lower(), str(d.get("category") or "static").lower()
        by_status[st], by_category[cat] = by_status.get(st, 0) + 1, by_category.get(cat, 0) + 1
        if st == "open":
            open_items.append({
                "defect_id": str(d.get("defect_id") or ""), "title": str(d.get("title") or ""), "category": cat,
                "severity": str(d.get("severity") or "medium"), "node_ids": list(d.get("node_ids") or []),
                "edge_ids": list(d.get("edge_ids") or []), "behavior_ids": list(d.get("behavior_ids") or []),
                "note": str((d.get("before") or {}).get("note") or ""),
            })
    return {"total": len(defects), "by_status": by_status, "by_category": by_category, "open_count": by_status.get("open", 0), "fixed_count": by_status.get("fixed", 0), "open_defects": open_items}
