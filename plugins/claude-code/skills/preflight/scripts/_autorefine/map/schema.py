"""Exploration map schema constants, copy-hygiene validators, and basic map helpers."""

from __future__ import annotations

import re
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso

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


def load_map(path: str) -> dict[str, Any]:
    """Load an exploration_map.json file from disk."""
    return load_json(path)


def save_map(path: str, payload: dict[str, Any]) -> None:
    """Atomically write an exploration_map.json payload to disk with refreshed `updated_at`."""
    payload["updated_at"] = utc_now_iso()
    save_json(path, payload)


def validate_screen_id(raw: str | None, field_name: str = "screen_id") -> str:
    """Validate and return a canonical lowercase ASCII screen slug."""
    sid = str(raw or "").strip()
    if not sid or not SCREEN_ID_RE.match(sid):
        raise ValueError(
            f"Invalid {field_name} {raw!r}; expected canonical lowercase slug matching ^[a-z][a-z0-9_-]*$ "
            "(no spaces, parentheses, arrows, or slashes)."
        )
    return sid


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
    """Normalize and validate Change-First, complete-sentence `what_changed` bullets."""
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


def normalize_round_status(raw: str | None, default: str = "passed") -> str:
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return default
    if cleaned not in VALID_ROUND_STATUSES:
        raise ValueError(f"Invalid round status {raw!r}; expected one of {VALID_ROUND_STATUSES}")
    return cleaned


def ensure_screen(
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
        "title": title.strip() if title and title.strip() else sid.replace("-", " ").replace("_", " ").title(),
        "description": "",
        "accessibility_summary": "",
        "sample_frame": None,
    }
    screens.append(created)
    return created


def find_path(data: dict[str, Any], path_id: str) -> dict[str, Any]:
    """Locate an exploration path by `path_id` or raise KeyError."""
    for item in data.get("paths", []):
        if item.get("path_id") == path_id:
            return item
    raise KeyError(f"Exploration path not found: {path_id}")


def path_traversed_screens(path_entry: dict[str, Any]) -> set[str]:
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


def normalize_annotations(raw_annotations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize defect highlight bounding boxes to clamped `[0.0, 1.0]` coordinates."""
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
            f"Defect '{did}' cannot transition to status='fixed' without verified after-frame or after-video evidence."
        )


def check_path_passed_preconditions(path_entry: dict[str, Any]) -> list[str]:
    """Return precondition violations when an exploration path claims `status == 'passed'`."""
    if str(path_entry.get("status") or "").strip().lower() != "passed":
        return []
    pid = str(path_entry.get("path_id") or "<unknown>")
    errors: list[str] = []
    for d in path_entry.get("defects") or []:
        if not isinstance(d, dict):
            continue
        if str(d.get("status") or "open").strip().lower() == "open":
            errors.append(
                f"Path '{pid}' cannot have status='passed' while defect '{d.get('defect_id')}' has status='open'."
            )
    for st in path_entry.get("steps") or []:
        ip = st.get("interaction_pair") if isinstance(st, dict) else None
        if not isinstance(ip, dict):
            continue
        ip_state = str(ip.get("state") or "not_captured").strip().lower()
        ip_verdict = ip.get("verdict")
        if ip_state in ("not_captured", "unmatched") or ip_verdict in ("missing", "unresolved"):
            errors.append(
                f"Path '{pid}' cannot have status='passed' while interaction_pair '{ip.get('pair_id')}' "
                f"has state='{ip_state}' and verdict={ip_verdict!r}."
            )
    return errors


def validate_path_status_transition(path_entry: dict[str, Any]) -> None:
    """Raise ValueError when an exploration path violates `status == 'passed'` preconditions."""
    errors = check_path_passed_preconditions(path_entry)
    if errors:
        raise ValueError("; ".join(errors))
