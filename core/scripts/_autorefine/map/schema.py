"""Exploration state graph (`exploration_map.json` v2) schema constants and helpers."""

from __future__ import annotations

import re
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso, validate_slug

MAP_SCHEMA_VERSION = 2
ENTRY_NODE_ID = "entry"
VALID_NODE_KINDS = ("entry", "state")
VALID_EDGE_KINDS = ("launch", "ui_action", "environment_change", "dataset_change")
VALID_EDGE_STATUSES = ("pending", "in_progress", "passed", "deferred", "skipped")
VALID_SURFACE_KINDS = ("accessibility", "responder_chain", "keyboard", "menu", "gesture", "dom", "runtime")
SCREEN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


def load_map(path: str) -> dict[str, Any]:
    """Load an `exploration_map.json` file from disk."""
    return load_json(path)


def save_map(path: str, payload: dict[str, Any]) -> None:
    """Atomically write an `exploration_map.json` v2 payload to disk with refreshed `updated_at`."""
    payload["schema_version"] = MAP_SCHEMA_VERSION
    payload["entry_node_id"] = ENTRY_NODE_ID
    payload["updated_at"] = utc_now_iso()
    save_json(path, payload)


def validate_screen_id(raw: str | None, field_name: str = "screen") -> str:
    """Validate and return a canonical lowercase ASCII screen slug."""
    sid = str(raw or "").strip()
    if not sid or not SCREEN_ID_RE.match(sid):
        raise ValueError(
            f"Invalid {field_name} {raw!r}; expected canonical lowercase slug matching ^[a-z][a-z0-9_-]*$."
        )
    return sid


def normalize_capture_ref(raw: Any) -> str | dict[str, Any] | None:
    """Normalize a capture reference (string path or structured capture span object)."""
    if raw is None:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    if isinstance(raw, dict):
        frames = [str(f).strip() for f in (raw.get("frames") or []) if str(f).strip()]
        settled = str(raw.get("settled_frame") or "").strip() or (frames[-1] if frames else None)
        if settled and not frames:
            frames = [settled]
        span: dict[str, Any] = {}
        if raw.get("run_dir"):
            span["run_dir"] = str(raw["run_dir"]).strip()
        if raw.get("case_id"):
            span["case_id"] = str(raw["case_id"]).strip()
        if frames:
            span["frames"] = frames
        if settled:
            span["settled_frame"] = settled
        if raw.get("video"):
            span["video"] = str(raw["video"]).strip()
        if raw.get("clip_start_sec") is not None:
            span["clip_start_sec"] = float(raw["clip_start_sec"])
        if raw.get("clip_end_sec") is not None:
            span["clip_end_sec"] = float(raw["clip_end_sec"])
        if raw.get("note"):
            span["note"] = str(raw["note"]).strip()
        return span or None
    raise ValueError("Capture reference must be a file path string or structured capture object.")


def extract_capture_frames(capture: Any) -> list[str]:
    """Return ordered frame paths from a capture string or structured capture span."""
    if isinstance(capture, str) and capture.strip():
        return [capture.strip()]
    if isinstance(capture, dict):
        frames = [str(f).strip() for f in (capture.get("frames") or []) if str(f).strip()]
        if frames:
            return frames
        settled = str(capture.get("settled_frame") or capture.get("frame") or "").strip()
        return [settled] if settled else []
    return []


def extract_capture_settled_frame(capture: Any) -> str | None:
    """Return the representative settled frame path from a capture string or structured span."""
    if isinstance(capture, str) and capture.strip():
        return capture.strip()
    if isinstance(capture, dict):
        settled = str(capture.get("settled_frame") or capture.get("frame") or "").strip()
        if settled:
            return settled
        frames = extract_capture_frames(capture)
        return frames[-1] if frames else None
    return None


def find_node(data: dict[str, Any], node_id: str) -> dict[str, Any]:
    """Locate a node by `id` or raise KeyError."""
    for node in data.get("nodes") or []:
        if isinstance(node, dict) and node.get("id") == node_id:
            return node
    raise KeyError(f"Exploration node not found: {node_id}")


def find_edge(data: dict[str, Any], edge_id: str) -> dict[str, Any]:
    """Locate an edge by `id` or raise KeyError."""
    for edge in data.get("edges") or []:
        if isinstance(edge, dict) and edge.get("id") == edge_id:
            return edge
    raise KeyError(f"Exploration edge not found: {edge_id}")


def normalize_surface(raw: Any) -> dict[str, str] | None:
    """Normalize an interaction surface descriptor `{kind, target}`."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("edge.surface must be a JSON object with 'kind' and 'target'.")
    kind = str(raw.get("kind") or "").strip().lower()
    target = str(raw.get("target") or "").strip()
    if not kind:
        raise ValueError("edge.surface.kind must be non-empty.")
    if not target:
        raise ValueError("edge.surface.target must be non-empty.")
    return {"kind": kind, "target": target}


def clean_behavior_id_list(raw_ids: list[str] | None) -> list[str]:
    """Validate and deduplicate behavior IDs attached to an edge."""
    out: list[str] = []
    for raw in raw_ids or []:
        s = str(raw or "").strip()
        if not s:
            continue
        bid = validate_slug(s, "behavior_ids")
        if bid not in out:
            out.append(bid)
    return out
