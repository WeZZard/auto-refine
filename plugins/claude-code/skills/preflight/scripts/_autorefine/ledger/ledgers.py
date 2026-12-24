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

# --- ledger/plain_language.py ---

QUOTED_SPAN_RE = re.compile(
    r'"[^"\n]{1,120}"|\'[^\'\n]{1,120}\'|\u201c[^\u201d\n]{1,120}\u201d'
)
HTML_TAG_LEAK_RE = re.compile(
    r"<\s*/?\s*(?:div|span|button|input|select|textarea|dialog|aside|section|header|footer|nav|main|form|ul|ol|li|table|tr|td|th|svg|canvas|a|p|h[1-6]|img|iframe)\b[^>]*>",
    re.IGNORECASE,
)
ATTR_SELECTOR_LEAK_RE = re.compile(
    r"\[(?:data-[a-z0-9_-]+|aria-[a-z0-9_-]+|role|type|class|id|name|href|src)\s*(?:[~|^$*]?=|\])",
    re.IGNORECASE,
)
TAG_CLASS_OR_ID_RE = re.compile(
    r"\b(?:div|span|button|input|dialog|aside|section|header|footer|nav|main|form|li|ul|tr|td|a|p|img)[.#][a-zA-Z_][a-zA-Z0-9_-]*"
)
UNQUOTED_SELECTOR_RE = re.compile(
    r"(?:^|[\s(])(?:\.[a-zA-Z_][a-zA-Z0-9_-]{1,}|#[a-zA-Z_][a-zA-Z0-9_-]{1,})\b"
)
DOM_API_LEAK_RE = re.compile(
    r"\b(?:document\.querySelector|getElementById|getElementsByClassName|classList\.)\b"
)


def validate_plain_behavior_text(
    text: str,
    field_name: str,
    *,
    allow_empty: bool = False,
) -> str:
    """
    Ensure behavior statements describe user-visible behavior rather than DOM/CSS syntax,
    while permitting quoted visible UI labels such as `'Choose "#general" in the sidebar.'`.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError(f"'{field_name}' must be a non-empty plain-language statement.")

    for pattern, label in (
        (HTML_TAG_LEAK_RE, "HTML tag"),
        (ATTR_SELECTOR_LEAK_RE, "CSS attribute selector"),
        (TAG_CLASS_OR_ID_RE, "DOM tag selector"),
        (DOM_API_LEAK_RE, "DOM API call"),
    ):
        match = pattern.search(cleaned)
        if match:
            raise ValueError(
                f"'{field_name}' contains implementation {label} '{match.group(0).strip()}'; "
                "describe what a person sees and does instead of DOM/CSS selectors."
            )

    unquoted = QUOTED_SPAN_RE.sub(" ", cleaned)
    sel_match = UNQUOTED_SELECTOR_RE.search(unquoted)
    if sel_match:
        token = sel_match.group(0).strip()
        raise ValueError(
            f"'{field_name}' contains unquoted CSS selector '{token}'; "
            "describe user-visible controls in plain language (or quote literal visible UI copy such as \"#general\")."
        )
    return cleaned


# --- ledger/behaviors.py ---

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


# --- ledger/defects.py ---

DEFECTS_SCHEMA_VERSION = 1
VALID_DEFECT_CATEGORIES = ("static", "motion")
VALID_DEFECT_SEVERITIES = ("high", "medium", "low")
VALID_DEFECT_STATUSES = ("open", "fixed", "deferred")
VALID_ANNOTATION_SIDES = ("both", "before", "after")
VALID_ANNOTATION_SOURCES = ("audit", "diff")


def normalize_annotations(
    raw_annotations: list[dict[str, Any]] | None,
    *,
    default_side: str = "both",
) -> list[dict[str, Any]]:
    """Normalize highlight bounding boxes to clamped `[0.0, 1.0]` coordinates."""
    if not raw_annotations:
        return []
    fallback_side = default_side if default_side in VALID_ANNOTATION_SIDES else "both"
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
        side_raw = str(raw.get("side") or fallback_side).strip().lower()
        side = side_raw if side_raw in VALID_ANNOTATION_SIDES else fallback_side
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


def validate_defect_status_transition(defect_obj: dict[str, Any]) -> None:
    """Enforce that a `fixed` defect includes verified `after.frame` or `after.video` evidence."""
    status = str(defect_obj.get("status") or "open").strip().lower()
    if status != "fixed":
        return
    after_obj = defect_obj.get("after")
    has_media = isinstance(after_obj, dict) and (
        bool(str(after_obj.get("frame") or "").strip())
        or bool(str(after_obj.get("video") or "").strip())
    )
    if not has_media:
        did = str(defect_obj.get("defect_id") or "<unknown>")
        raise ValueError(
            f"Defect '{did}' cannot transition to status='fixed' without verified after.frame or after.video evidence."
        )


def init_defects_file(defects_path: str, *, force_reset: bool = False) -> dict[str, Any]:
    """Initialize `<session_dir>/defects.json` (idempotent unless `force_reset=True`)."""
    now = utc_now_iso()
    if os.path.isfile(defects_path) and not force_reset:
        existing = load_json(defects_path)
        if not isinstance(existing.get("defects"), list):
            raise ValueError(f"Malformed 'defects' field in {defects_path}")
        existing.setdefault("schema_version", DEFECTS_SCHEMA_VERSION)
        existing.setdefault("created_at", now)
        existing["updated_at"] = now
        save_json(defects_path, existing)
        return existing
    payload: dict[str, Any] = {
        "schema_version": DEFECTS_SCHEMA_VERSION,
        "created_at": now,
        "updated_at": now,
        "defects": [],
    }
    save_json(defects_path, payload)
    return payload


def _clean_slug_list(values: list[str] | None, field_name: str) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        s = str(raw or "").strip()
        if not s:
            continue
        slug = validate_slug(s, field_name)
        if slug not in out:
            out.append(slug)
    return out


def record_defect(
    defects_path: str,
    *,
    defect_id: str,
    title: str | None = None,
    category: str | None = None,
    severity: str | None = None,
    status: str | None = None,
    node_ids: list[str] | None = None,
    edge_ids: list[str] | None = None,
    behavior_ids: list[str] | None = None,
    source_frame: str | None = None,
    source_note: str | None = None,
    before_frame: str | None = None,
    before_video: str | None = None,
    before_start: float | None = None,
    before_end: float | None = None,
    before_run: str | None = None,
    before_note: str | None = None,
    before_annotations: list[dict[str, Any]] | None = None,
    after_frame: str | None = None,
    after_video: str | None = None,
    after_start: float | None = None,
    after_end: float | None = None,
    after_run: str | None = None,
    after_note: str | None = None,
    after_annotations: list[dict[str, Any]] | None = None,
    annotations: list[dict[str, Any]] | None = None,
    what_changed: list[str] | None = None,
    fix_summary: str | None = None,
    changed_files: list[str] | None = None,
    round_id: str | None = None,
    wave: int | None = None,
    overwrite_before: bool = False,
) -> dict[str, Any]:
    """Create or update a defect entry in `<session_dir>/defects.json`."""
    did = validate_slug(defect_id, "defect_id")
    if category is not None and category not in VALID_DEFECT_CATEGORIES:
        raise ValueError(f"Invalid category '{category}'; expected one of {VALID_DEFECT_CATEGORIES}")
    if severity is not None and severity not in VALID_DEFECT_SEVERITIES:
        raise ValueError(f"Invalid severity '{severity}'; expected one of {VALID_DEFECT_SEVERITIES}")
    if status is not None and status not in VALID_DEFECT_STATUSES:
        raise ValueError(f"Invalid status '{status}'; expected one of {VALID_DEFECT_STATUSES}")

    data = load_json(defects_path) if os.path.isfile(defects_path) else init_defects_file(defects_path)
    defects: list[dict[str, Any]] = data.setdefault("defects", [])
    existing = next((d for d in defects if isinstance(d, dict) and d.get("defect_id") == did), None)
    now = utc_now_iso()

    if existing is None:
        if not (title and title.strip()):
            raise ValueError(f"Creating defect '{did}' requires --title.")
        entry: dict[str, Any] = {
            "defect_id": did,
            "title": title.strip(),
            "category": category or "static",
            "severity": severity or "medium",
            "status": status or "open",
            "round_id": (round_id.strip() or None) if isinstance(round_id, str) else None,
            "wave": wave if isinstance(wave, int) else None,
            "node_ids": _clean_slug_list(node_ids, "node_ids"),
            "edge_ids": _clean_slug_list(edge_ids, "edge_ids"),
            "behavior_ids": _clean_slug_list(behavior_ids, "behavior_ids"),
            "source_frame": (source_frame.strip() or None) if isinstance(source_frame, str) else None,
            "source_note": (source_note or "").strip(),
            "before": {
                "frame": before_frame,
                "video": before_video,
                "clip_start_sec": before_start,
                "clip_end_sec": before_end,
                "run_dir": before_run or "",
                "note": (before_note or "").strip(),
                "annotations": normalize_annotations(before_annotations, default_side="before"),
            },
            "after": {
                "frame": after_frame,
                "video": after_video,
                "clip_start_sec": after_start,
                "clip_end_sec": after_end,
                "run_dir": after_run or "",
                "note": (after_note or "").strip(),
                "annotations": normalize_annotations(after_annotations, default_side="after"),
            },
            "what_changed": [str(x).strip() for x in (what_changed or []) if str(x).strip()],
            "fix_summary": (fix_summary or "").strip(),
            "changed_files": [str(f).strip() for f in (changed_files or []) if str(f).strip()],
            "created_at": now,
            "updated_at": now,
        }
        if annotations:
            entry["annotations"] = normalize_annotations(annotations, default_side="both")
        validate_defect_status_transition(entry)
        defects.append(entry)
    else:
        cand = dict(existing)
        cand["before"] = dict(existing.get("before") or {})
        cand["after"] = dict(existing.get("after") or {})
        if title is not None and title.strip():
            cand["title"] = title.strip()
        if category is not None:
            cand["category"] = category
        if severity is not None:
            cand["severity"] = severity
        if status is not None:
            cand["status"] = status
        if round_id is not None:
            cand["round_id"] = round_id.strip() or None
        if wave is not None:
            cand["wave"] = wave
        if node_ids is not None:
            cand["node_ids"] = _clean_slug_list(node_ids, "node_ids")
        if edge_ids is not None:
            cand["edge_ids"] = _clean_slug_list(edge_ids, "edge_ids")
        if behavior_ids is not None:
            cand["behavior_ids"] = _clean_slug_list(behavior_ids, "behavior_ids")
        if source_frame is not None:
            cand["source_frame"] = source_frame.strip() or None
        if source_note is not None:
            cand["source_note"] = source_note.strip()

        b_obj = cand["before"]
        if before_frame is not None and (overwrite_before or not b_obj.get("frame")):
            b_obj["frame"] = before_frame
        if before_video is not None and (overwrite_before or not b_obj.get("video")):
            b_obj["video"] = before_video
        if before_start is not None and (overwrite_before or b_obj.get("clip_start_sec") is None):
            b_obj["clip_start_sec"] = before_start
        if before_end is not None and (overwrite_before or b_obj.get("clip_end_sec") is None):
            b_obj["clip_end_sec"] = before_end
        if before_run is not None and (overwrite_before or not b_obj.get("run_dir")):
            b_obj["run_dir"] = before_run
        if before_note is not None and (overwrite_before or not b_obj.get("note")):
            b_obj["note"] = before_note.strip()
        if before_annotations is not None:
            b_obj["annotations"] = normalize_annotations(before_annotations, default_side="before")

        a_obj = cand["after"]
        if after_frame is not None:
            a_obj["frame"] = after_frame
        if after_video is not None:
            a_obj["video"] = after_video
        if after_start is not None:
            a_obj["clip_start_sec"] = after_start
        if after_end is not None:
            a_obj["clip_end_sec"] = after_end
        if after_run is not None:
            a_obj["run_dir"] = after_run
        if after_note is not None:
            a_obj["note"] = after_note.strip()
        if after_annotations is not None:
            a_obj["annotations"] = normalize_annotations(after_annotations, default_side="after")

        if annotations is not None:
            cand["annotations"] = normalize_annotations(annotations, default_side="both")
        if what_changed is not None:
            cand["what_changed"] = [str(x).strip() for x in what_changed if str(x).strip()]
        if fix_summary is not None:
            cand["fix_summary"] = fix_summary.strip()
        if changed_files is not None:
            cand["changed_files"] = [str(f).strip() for f in changed_files if str(f).strip()]
        cand["updated_at"] = now
        validate_defect_status_transition(cand)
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
    data = load_json(defects_path)
    raw = data.get("defects")
    if not isinstance(raw, list):
        raise ValueError(f"Malformed defects.json at {defects_path}: 'defects' must be a list.")
    return [d for d in raw if isinstance(d, dict)]


def summarize_defects(defects_path: str) -> dict[str, Any]:
    """Return defect counts by status and category plus open defect details."""
    defects = load_defects(defects_path)
    by_status = {k: 0 for k in VALID_DEFECT_STATUSES}
    by_category = {k: 0 for k in VALID_DEFECT_CATEGORIES}
    open_items: list[dict[str, Any]] = []
    for d in defects:
        st = str(d.get("status") or "open").lower()
        cat = str(d.get("category") or "static").lower()
        by_status[st] = by_status.get(st, 0) + 1
        by_category[cat] = by_category.get(cat, 0) + 1
        if st == "open":
            open_items.append(
                {
                    "defect_id": str(d.get("defect_id") or ""),
                    "title": str(d.get("title") or ""),
                    "category": cat,
                    "severity": str(d.get("severity") or "medium"),
                    "node_ids": list(d.get("node_ids") or []),
                    "edge_ids": list(d.get("edge_ids") or []),
                    "behavior_ids": list(d.get("behavior_ids") or []),
                    "note": str((d.get("before") or {}).get("note") or ""),
                }
            )
    return {
        "total": len(defects),
        "by_status": by_status,
        "by_category": by_category,
        "open_count": by_status.get("open", 0),
        "fixed_count": by_status.get("fixed", 0),
        "open_defects": open_items,
    }
