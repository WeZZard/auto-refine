"""Plain-language validation and defects.json ledger (Layer 1)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Callable

from _autorefine.primitives import (
    add_command, is_real_image_file, load_json, locked_file, parse_json_argument, save_json, sha256_file, split_optional_csv,
    utc_now_iso, validate_image_reference, validate_slug,
)

QUOTED_SPAN_RE = re.compile(r'"[^"\n]{1,120}"|\'[^\'\n]{1,120}\'|\u201c[^\u201d\n]{1,120}\u201d')
_PLAIN_TEXT_LEAKS = (
    (re.compile(r"<\s*/?\s*(?:div|span|button|input|select|textarea|dialog|aside|section|header|footer|nav|main|form|ul|ol|li|table|tr|td|th|svg|canvas|a|p|h[1-6]|img|iframe)\b[^>]*>", re.I), "HTML tag"),
    (re.compile(r"\[(?:data-[a-z0-9_-]+|aria-[a-z0-9_-]+|role|type|class|id|name|href|src)\s*(?:[~|^$*]?=|\])", re.I), "CSS attribute selector"),
    (re.compile(r"\b(?:div|span|button|input|dialog|aside|section|header|footer|nav|main|form|li|ul|tr|td|a|p|img)[.#][a-zA-Z_][a-zA-Z0-9_-]*"), "DOM tag selector"),
    (re.compile(r"\b(?:document\.querySelector|getElementById|getElementsByClassName|classList\.)\b"), "DOM API call"),
)
UNQUOTED_SELECTOR_RE = re.compile(r"(?:^|[\s(])(?:\.[a-zA-Z_][a-zA-Z0-9_-]{1,}|#[a-zA-Z_][a-zA-Z0-9_-]{1,})\b")

DEFECTS_SCHEMA_VERSION = 1
VALID_DEFECT_CATEGORIES = ("static", "motion")
VALID_DEFECT_SEVERITIES = ("high", "medium", "low")
VALID_DEFECT_STATUSES = ("open", "fixed", "deferred")
VALID_ANNOTATION_SIDES = ("both", "before", "after")
VALID_ANNOTATION_SOURCES = ("audit", "diff")


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _clean_slug_list(values: list[str] | None, field_name: str) -> list[str]:
    out: list[str] = []
    for raw in values or []:
        text = str(raw or "").strip()
        if not text:
            continue
        slug = validate_slug(text, field_name)
        if slug not in out:
            out.append(slug)
    return out


def validate_and_hash_frames(
    frames: list[str] | None, anchor_dir: str, *, field_name: str, require_existing: bool, empty_error: str,
) -> tuple[list[str], list[str]]:
    validated = [
        validate_image_reference(str(f), anchor_dir=anchor_dir, field_name=field_name)
        for f in (frames or []) if str(f).strip()
    ]
    if not validated:
        raise ValueError(empty_error)

    digests: list[str] = []
    for ref in validated:
        candidates = [ref] if (os.path.isabs(ref) or not anchor_dir) else [os.path.join(anchor_dir, ref), ref]
        resolved = next((cand for cand in candidates if os.path.isfile(cand)), None)
        if resolved is None:
            if require_existing:
                raise ValueError(f"{field_name} '{ref}' does not exist on disk.")
            digests.append(f"ref:{ref}")
        elif not is_real_image_file(resolved):
            raise ValueError(f"{field_name} '{ref}' is not a valid raster image file.")
        else:
            digests.append(sha256_file(resolved))
    return validated, digests


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class PlainTextValidator:
    """Validates plain-language behavior descriptions free of DOM/CSS syntax leaks."""

    @classmethod
    def validate(cls, text: str, field_name: str, *, allow_empty: bool = False) -> str:
        """Ensure behavior statements describe user-visible behavior rather than DOM/CSS syntax."""
        cleaned = (text or "").strip()
        if not cleaned:
            if allow_empty:
                return ""
            raise ValueError(f"'{field_name}' must be a non-empty plain-language statement.")

        for pattern, label in _PLAIN_TEXT_LEAKS:
            match = pattern.search(cleaned)
            if match:
                leaked = match.group(0).strip()
                raise ValueError(
                    f"'{field_name}' contains implementation {label} '{leaked}'; "
                    "describe what a person sees and does instead of DOM/CSS selectors."
                )

        sel_match = UNQUOTED_SELECTOR_RE.search(QUOTED_SPAN_RE.sub(" ", cleaned))
        if sel_match:
            selector = sel_match.group(0).strip()
            raise ValueError(
                f"'{field_name}' contains unquoted CSS selector '{selector}'; "
                'describe user-visible controls in plain language (or quote literal visible UI copy such as "#general").'
            )
        return cleaned


class DefectLedger:
    """Manages standalone defect tracking, annotations, and status transitions in `defects.json`."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)

    @classmethod
    def normalize_annotations(
        cls, raw_annotations: list[dict[str, Any]] | None, *, default_side: str = "both",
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
                x, y, w, h = (float(raw.get(k, 0.0)) for k in ("x", "y", "w", "h"))
            except (TypeError, ValueError):
                continue

            x = max(0.0, min(0.99, x))
            y = max(0.0, min(0.99, y))
            side = str(raw.get("side") or fallback_side).strip().lower()
            source = str(raw.get("source") or "audit").strip().lower()
            entry: dict[str, Any] = {
                "x": round(x, 4), "y": round(y, 4),
                "w": round(max(0.01, min(1.0 - x, w)), 4), "h": round(max(0.01, min(1.0 - y, h)), 4),
                "label": str(raw.get("label") or "").strip(),
                "side": side if side in VALID_ANNOTATION_SIDES else fallback_side,
                "source": source if source in VALID_ANNOTATION_SOURCES else "audit",
            }
            note = str(raw.get("note") or "").strip()
            if note:
                entry["note"] = note
            normalized.append(entry)
        return normalized

    @classmethod
    def validate_status_transition(cls, defect_obj: dict[str, Any]) -> None:
        """Enforce that a `fixed` defect includes verified `after.frame` or `after.video` evidence."""
        if str(defect_obj.get("status") or "open").strip().lower() != "fixed":
            return
        after_obj = defect_obj.get("after")
        has_evidence = isinstance(after_obj, dict) and any(
            bool(str(after_obj.get(key) or "").strip()) for key in ("frame", "video")
        )
        if not has_evidence:
            defect_id = defect_obj.get("defect_id") or "<unknown>"
            raise ValueError(
                f"Defect '{defect_id}' cannot transition to status='fixed' "
                "without verified after.frame or after.video evidence."
            )

    @classmethod
    def _merge_side(
        cls, existing: dict[str, Any] | None, *, frame: str | None, video: str | None, start: float | None,
        end: float | None, run_dir: str | None, note: str | None, annotations: list[dict[str, Any]] | None,
        default_side: str, overwrite: bool,
    ) -> dict[str, Any]:
        side: dict[str, Any] = dict(existing or {
            "frame": None, "video": None, "clip_start_sec": None, "clip_end_sec": None,
            "run_dir": "", "note": "", "annotations": [],
        })
        updates = (
            ("frame", frame), ("video", video), ("clip_start_sec", start), ("clip_end_sec", end),
            ("run_dir", run_dir), ("note", note.strip() if note is not None else None),
        )
        for key, value in updates:
            if value is not None and (overwrite or side.get(key) in (None, "")):
                side[key] = value
        if annotations is not None:
            side["annotations"] = cls.normalize_annotations(annotations, default_side=default_side)
        return side

    def init(self, *, force_reset: bool = False) -> dict[str, Any]:
        """Initialize `<session_dir>/defects.json` (idempotent unless `force_reset=True`)."""
        with locked_file(self.path):
            now = utc_now_iso()
            if os.path.isfile(self.path) and not force_reset:
                data = load_json(self.path)
                if not isinstance(data.get("defects"), list):
                    raise ValueError(f"Malformed 'defects' field in {self.path}")
                data.setdefault("schema_version", DEFECTS_SCHEMA_VERSION)
                data.setdefault("created_at", now)
                data["updated_at"] = now
            else:
                data = {"schema_version": DEFECTS_SCHEMA_VERSION, "created_at": now, "updated_at": now, "defects": []}
            save_json(self.path, data)
            return data

    def record(
        self, *, defect_id: str, title: str | None = None, category: str | None = None, severity: str | None = None,
        status: str | None = None, node_ids: list[str] | None = None, edge_ids: list[str] | None = None,
        behavior_ids: list[str] | None = None, source_frame: str | None = None, source_note: str | None = None,
        before_frame: str | None = None, before_video: str | None = None, before_start: float | None = None,
        before_end: float | None = None, before_run: str | None = None, before_note: str | None = None,
        before_annotations: list[dict[str, Any]] | None = None, after_frame: str | None = None,
        after_video: str | None = None, after_start: float | None = None, after_end: float | None = None,
        after_run: str | None = None, after_note: str | None = None,
        after_annotations: list[dict[str, Any]] | None = None, annotations: list[dict[str, Any]] | None = None,
        what_changed: list[str] | None = None, fix_summary: str | None = None,
        changed_files: list[str] | None = None, round_id: str | None = None, wave: int | None = None,
        overwrite_before: bool = False,
    ) -> dict[str, Any]:
        """Create or update a defect entry in `<session_dir>/defects.json`."""
        did = validate_slug(defect_id, "defect_id")
        enum_checks = (
            (category, VALID_DEFECT_CATEGORIES, "category"),
            (severity, VALID_DEFECT_SEVERITIES, "severity"),
            (status, VALID_DEFECT_STATUSES, "status"),
        )
        for value, allowed, field_name in enum_checks:
            if value is not None and value not in allowed:
                raise ValueError(f"Invalid {field_name} '{value}'; expected one of {allowed}")

        with locked_file(self.path):
            data = load_json(self.path) if os.path.isfile(self.path) else self.init()
            defects = data.setdefault("defects", [])
            existing = next((d for d in defects if isinstance(d, dict) and d.get("defect_id") == did), None)
            now = utc_now_iso()

            if existing is None:
                if not title or not title.strip():
                    raise ValueError(f"Creating defect '{did}' requires --title.")
                candidate: dict[str, Any] = {
                    "defect_id": did, "title": title.strip(), "category": "static", "severity": "medium", "status": "open",
                    "round_id": None, "wave": None, "node_ids": [], "edge_ids": [], "behavior_ids": [],
                    "source_frame": None, "source_note": "", "before": {}, "after": {},
                    "what_changed": [], "fix_summary": "", "changed_files": [], "created_at": now,
                }
            else:
                candidate = dict(existing)

            if title is not None and title.strip():
                candidate["title"] = title.strip()
            if round_id is not None:
                candidate["round_id"] = round_id.strip() or None
            if source_frame is not None:
                candidate["source_frame"] = source_frame.strip() or None

            scalar_updates: tuple[tuple[str, Any], ...] = (
                ("category", category), ("severity", severity), ("status", status), ("wave", wave),
                ("source_note", source_note.strip() if source_note is not None else None),
                ("fix_summary", fix_summary.strip() if fix_summary is not None else None),
                ("node_ids", _clean_slug_list(node_ids, "node_ids") if node_ids is not None else None),
                ("edge_ids", _clean_slug_list(edge_ids, "edge_ids") if edge_ids is not None else None),
                ("behavior_ids", _clean_slug_list(behavior_ids, "behavior_ids") if behavior_ids is not None else None),
                ("what_changed", [str(x).strip() for x in what_changed if str(x).strip()] if what_changed is not None else None),
                ("changed_files", [str(f).strip() for f in changed_files if str(f).strip()] if changed_files is not None else None),
            )
            for key, value in scalar_updates:
                if value is not None:
                    candidate[key] = value

            if annotations is not None and (annotations or existing is not None):
                candidate["annotations"] = self.normalize_annotations(annotations, default_side="both")

            candidate["before"] = self._merge_side(
                existing.get("before") if existing else None, frame=before_frame, video=before_video, start=before_start,
                end=before_end, run_dir=before_run, note=before_note, annotations=before_annotations,
                default_side="before", overwrite=True if existing is None else overwrite_before,
            )
            candidate["after"] = self._merge_side(
                existing.get("after") if existing else None, frame=after_frame, video=after_video, start=after_start,
                end=after_end, run_dir=after_run, note=after_note, annotations=after_annotations,
                default_side="after", overwrite=True,
            )
            candidate["updated_at"] = now
            self.validate_status_transition(candidate)

            if existing is None:
                defects.append(candidate)
                entry = candidate
            else:
                existing.clear()
                existing.update(candidate)
                entry = existing

            data["updated_at"] = now
            save_json(self.path, data)
            return entry

    def load(self) -> list[dict[str, Any]]:
        """Return validated list of defect dicts from `defects.json` (or `[]` if absent)."""
        if not os.path.isfile(self.path):
            return []
        raw = load_json(self.path).get("defects")
        if not isinstance(raw, list):
            raise ValueError(f"Malformed defects.json at {self.path}: 'defects' must be a list.")
        return [defect for defect in raw if isinstance(defect, dict)]

    @classmethod
    def summarize_data(cls, defects: list[dict[str, Any]]) -> dict[str, Any]:
        """Return defect counts by status and category from an in-memory defect list."""
        by_status = {status: 0 for status in VALID_DEFECT_STATUSES}
        by_category = {cat: 0 for cat in VALID_DEFECT_CATEGORIES}
        open_items: list[dict[str, Any]] = []

        for defect in defects:
            status = str(defect.get("status") or "open").lower()
            category = str(defect.get("category") or "static").lower()
            by_status[status] = by_status.get(status, 0) + 1
            by_category[category] = by_category.get(category, 0) + 1
            if status == "open":
                open_items.append({
                    "defect_id": str(defect.get("defect_id") or ""), "title": str(defect.get("title") or ""),
                    "category": category, "severity": str(defect.get("severity") or "medium"),
                    "node_ids": list(defect.get("node_ids") or []), "edge_ids": list(defect.get("edge_ids") or []),
                    "behavior_ids": list(defect.get("behavior_ids") or []),
                    "note": str((defect.get("before") or {}).get("note") or ""),
                })

        return {
            "total": len(defects), "by_status": by_status, "by_category": by_category,
            "open_count": by_status.get("open", 0), "fixed_count": by_status.get("fixed", 0),
            "open_defects": open_items,
        }

    def summarize(self) -> dict[str, Any]:
        """Return defect counts by status and category plus open defect details."""
        return self.summarize_data(self.load())


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

validate_plain_behavior_text = PlainTextValidator.validate
normalize_annotations = DefectLedger.normalize_annotations
summarize_defects_data = DefectLedger.summarize_data


def init_defects_file(defects_path: str, *, force_reset: bool = False) -> dict[str, Any]:
    return DefectLedger(defects_path).init(force_reset=force_reset)


def record_defect(
    defects_path: str, *, defect_id: str, title: str | None = None, category: str | None = None,
    severity: str | None = None, status: str | None = None, node_ids: list[str] | None = None,
    edge_ids: list[str] | None = None, behavior_ids: list[str] | None = None,
    source_frame: str | None = None, source_note: str | None = None,
    before_frame: str | None = None, before_video: str | None = None, before_start: float | None = None,
    before_end: float | None = None, before_run: str | None = None, before_note: str | None = None,
    before_annotations: list[dict[str, Any]] | None = None, after_frame: str | None = None,
    after_video: str | None = None, after_start: float | None = None, after_end: float | None = None,
    after_run: str | None = None, after_note: str | None = None,
    after_annotations: list[dict[str, Any]] | None = None, annotations: list[dict[str, Any]] | None = None,
    what_changed: list[str] | None = None, fix_summary: str | None = None,
    changed_files: list[str] | None = None, round_id: str | None = None, wave: int | None = None,
    overwrite_before: bool = False,
) -> dict[str, Any]:
    return DefectLedger(defects_path).record(
        defect_id=defect_id, title=title, category=category, severity=severity, status=status,
        node_ids=node_ids, edge_ids=edge_ids, behavior_ids=behavior_ids, source_frame=source_frame,
        source_note=source_note, before_frame=before_frame, before_video=before_video, before_start=before_start,
        before_end=before_end, before_run=before_run, before_note=before_note, before_annotations=before_annotations,
        after_frame=after_frame, after_video=after_video, after_start=after_start, after_end=after_end,
        after_run=after_run, after_note=after_note, after_annotations=after_annotations, annotations=annotations,
        what_changed=what_changed, fix_summary=fix_summary, changed_files=changed_files,
        round_id=round_id, wave=wave, overwrite_before=overwrite_before,
    )


def load_defects(defects_path: str) -> list[dict[str, Any]]:
    return DefectLedger(defects_path).load()


def summarize_defects(defects_path: str) -> dict[str, Any]:
    return DefectLedger(defects_path).summarize()

# ---------------------------------------------------------------------------
# CLI subcommand handler (`autorefine.py defects ...`)
# ---------------------------------------------------------------------------


def _resolve_defects_path(args: argparse.Namespace) -> str:
    if getattr(args, "defects", None):
        return os.path.abspath(args.defects)
    return os.path.abspath(os.path.join(args.session_dir, "defects.json"))


def _def_cmd_init(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    payload = init_defects_file(path, force_reset=args.force_reset)
    print(json.dumps({"defects_path": path, **payload}, indent=2))
    return 0


def _def_cmd_record(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    wc_json = parse_json_argument(args.what_changed_json, "--what-changed-json", list)
    wc_items = (
        list(wc_json or []) + list(args.what_changed or [])
        if (wc_json is not None or args.what_changed is not None)
        else None
    )
    entry = record_defect(
        path,
        defect_id=args.defect_id,
        title=args.title,
        category=args.category,
        severity=args.severity,
        status=args.status,
        node_ids=split_optional_csv(args.node_ids),
        edge_ids=split_optional_csv(args.edge_ids),
        behavior_ids=split_optional_csv(args.behavior_ids),
        source_frame=args.source_frame,
        source_note=args.source_note,
        before_frame=args.before_frame,
        before_video=args.before_video,
        before_start=args.before_start,
        before_end=args.before_end,
        before_run=args.before_run,
        before_note=args.before_note,
        before_annotations=parse_json_argument(args.before_annotations_json, "--before-annotations-json", list),
        after_frame=args.after_frame,
        after_video=args.after_video,
        after_start=args.after_start,
        after_end=args.after_end,
        after_run=args.after_run,
        after_note=args.after_note,
        after_annotations=parse_json_argument(args.after_annotations_json, "--after-annotations-json", list),
        annotations=parse_json_argument(args.annotations_json, "--annotations-json", list),
        what_changed=wc_items,
        fix_summary=args.fix_summary,
        changed_files=split_optional_csv(args.changed_files),
        round_id=args.round_id,
        wave=args.wave,
        overwrite_before=args.overwrite_before,
    )
    print(json.dumps(entry, indent=2))
    return 0


def _def_cmd_list(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    defects = load_defects(path)
    if args.status:
        defects = [d for d in defects if str(d.get("status") or "").lower() == args.status]
    print(json.dumps({"defects_path": path, "count": len(defects), "defects": defects}, indent=2))
    return 0


def _def_cmd_summarize(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    print(json.dumps({"defects_path": path, **summarize_defects(path)}, indent=2))
    return 0


def build_defects_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autorefine.py defects",
        description="Track defects and their evidence in <session_dir>/defects.json.",
        epilog="Use COMMAND --help for examples. Invalid inputs exit 2.",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add_location(p: argparse.ArgumentParser) -> None:
        p.add_argument("--session-dir", default=".", help="Locate defects.json here (default: current directory).")
        p.add_argument("--defects", default=None, help="Use this ledger file instead of --session-dir/defects.json.")

    p_init = add_command(
        sub, "init", "Initialize defects.json and print the JSON ledger and path.",
        "Preserve existing defects unless explicitly reset.", example='--session-dir "$session_dir"',
    )
    add_location(p_init)
    p_init.add_argument("--force-reset", action="store_true", help="Discard all existing defects and create an empty ledger.")
    p_init.set_defaults(func=_def_cmd_init)

    p_rec = add_command(
        sub, "record", "Create or update a defect and print the saved JSON entry.",
        "New entries require --title. Reuse the ID after verification. A fixed defect requires "
        "--after-frame or --after-video evidence. Invalid transitions exit 2. Use session-relative "
        "media paths. Supply annotations inline or as a JSON file containing an array of boxes "
        "with x, y, w and h in [0, 1] and an optional label.",
        example='--session-dir "$session_dir" --defect-id clipping --title "Toolbar clips" --round-id r1 --wave 1 --edge-ids e0 '
                '--before-frame run-1/inbox.png --before-annotations-json \'[{"x":0.6,"y":0,"w":0.4,"h":0.1}]\'',
    )
    add_location(p_rec)
    p_rec.add_argument("--defect-id", required=True, help="Use a stable lowercase slug, such as toolbar_clip.")
    p_rec.add_argument("--title", default=None, help="Describe the visible issue. Required on creation.")
    p_rec.add_argument("--category", default=None, choices=list(VALID_DEFECT_CATEGORIES),
                       help="Classify the evidence as a still image or a transition (default: static).")
    p_rec.add_argument("--severity", default=None, choices=list(VALID_DEFECT_SEVERITIES),
                       help="Set the impact on users (default: medium).")
    p_rec.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES),
                       help="Track the issue from open (default) to fixed or deferred.")
    for kind in ("node", "edge", "behavior"):
        p_rec.add_argument(f"--{kind}-ids", default=None, help=f"List affected {kind} IDs, separated by commas.")
    p_rec.add_argument("--source-frame", default=None, help="Compare a source frame with the destination before and after a fix.")
    p_rec.add_argument("--source-note", default=None, help="Describe the appearance observed in the source.")
    for side in ("before", "after"):
        p_rec.add_argument(f"--{side}-frame", default=None, help=f"Attach a destination frame from {side} the fix.")
        p_rec.add_argument(f"--{side}-video", default=None, help=f"Attach a destination recording from {side} the fix.")
        p_rec.add_argument(f"--{side}-start", type=float, default=None, help="Start the clip at this offset in seconds.")
        p_rec.add_argument(f"--{side}-end", type=float, default=None, help="End the clip at this offset in seconds.")
        p_rec.add_argument(f"--{side}-run", default=None, help="Identify the run-N directory for this evidence.")
        p_rec.add_argument(f"--{side}-note", default=None, help=f"Describe what is visible {side} the fix.")
        p_rec.add_argument(f"--{side}-annotations-json", default=None, help=f"Replace the {side} image's annotation boxes.")
    p_rec.add_argument("--annotations-json", default=None, help="Replace shared boxes. Set side to before, after or both (default).")
    p_rec.add_argument("--what-changed", action="append", default=None,
                       help="Describe one visible change in a sentence. Repeat for up to three report bullets.")
    p_rec.add_argument("--what-changed-json", default=None, help="Supply a JSON string array or file before any --what-changed entries.")
    p_rec.add_argument("--fix-summary", default=None, help="Explain how the issue was fixed.")
    p_rec.add_argument("--changed-files", default=None, help="List modified paths, separated by commas.")
    p_rec.add_argument("--round-id", default=None, help="Link the round that exposed the issue.")
    p_rec.add_argument("--wave", type=int, default=None, help="Record the wave number.")
    p_rec.add_argument("--overwrite-before", action="store_true",
                       help="Replace previously saved before media, timing, run or notes. The default fills gaps only.")
    p_rec.set_defaults(func=_def_cmd_record)

    p_list = add_command(
        sub, "list", "Print matching defects and their count as JSON.",
        example='--session-dir "$session_dir" --status open',
    )
    add_location(p_list)
    p_list.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES),
                        help="Return only this status. Defaults to all defects.")
    p_list.set_defaults(func=_def_cmd_list)

    p_sum = add_command(
        sub, "summarize", "Print JSON counts by status and category with the remaining open items.",
        example='--session-dir "$session_dir"',
    )
    add_location(p_sum)
    p_sum.set_defaults(func=_def_cmd_summarize)

    return parser


def defects_cli_main(argv: list[str] | None = None, *, after_write: Callable[[str], None] | None = None) -> int:
    args = build_defects_parser().parse_args(argv)
    try:
        rc = args.func(args)
        if after_write and rc == 0 and args.command == "record":
            after_write(_resolve_defects_path(args))
        return rc
    except (RuntimeError, ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
