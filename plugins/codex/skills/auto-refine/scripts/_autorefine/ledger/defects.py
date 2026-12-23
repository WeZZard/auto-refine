"""Standalone defect ledger (`<session_dir>/defects.json`) operations."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso, validate_slug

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
