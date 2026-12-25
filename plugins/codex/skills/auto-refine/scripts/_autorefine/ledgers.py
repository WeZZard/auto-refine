"""Plain-language validation, behaviors.json ledger, and defects.json ledger (Layer 1)."""

from __future__ import annotations

import json
import os
import re
from contextlib import contextmanager
from typing import Any, Iterator

from _autorefine.primitives import (
    is_real_image_file, load_json, locked_file, locked_files, save_json, sha256_file, sha256_text,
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

BEHAVIORS_SCHEMA_VERSION = 2
VALID_BEHAVIOR_STATUSES = ("pending", "under_review", "implemented", "missing", "unresolved")
CLI_MUTABLE_BEHAVIOR_STATUSES = ("pending", "missing", "unresolved")

DEFECTS_SCHEMA_VERSION = 1
VALID_DEFECT_CATEGORIES = ("static", "motion")
VALID_DEFECT_SEVERITIES = ("high", "medium", "low")
VALID_DEFECT_STATUSES = ("open", "fixed", "deferred")
VALID_ANNOTATION_SIDES = ("both", "before", "after")
VALID_ANNOTATION_SOURCES = ("audit", "diff")


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _init_ledger_file(
    path: str, items_key: str, schema_version: int, *, force_reset: bool = False, overwrite_version: bool = False,
) -> dict[str, Any]:
    now = utc_now_iso()
    if os.path.isfile(path) and not force_reset:
        existing = load_json(path)
        if not isinstance(existing.get(items_key), list):
            raise ValueError(f"Malformed '{items_key}' field in {path}")
        if overwrite_version:
            existing["schema_version"] = schema_version
        else:
            existing["schema_version"] = existing.get("schema_version", schema_version)
        existing.setdefault("created_at", now)
        existing["updated_at"] = now
        save_json(path, existing)
        return existing

    payload: dict[str, Any] = {"schema_version": schema_version, "created_at": now, "updated_at": now, items_key: []}
    save_json(path, payload)
    return payload


def _load_or_init_ledger(
    path: str, items_key: str, schema_version: int, *, overwrite_version: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if os.path.isfile(path):
        data = load_json(path)
    else:
        data = _init_ledger_file(path, items_key, schema_version, overwrite_version=overwrite_version)
    return data, data.setdefault(items_key, [])


def _find_entry(items: list[Any], id_key: str, item_id: str) -> dict[str, Any] | None:
    for item in items:
        if isinstance(item, dict) and item.get(id_key) == item_id:
            return item
    return None


def _require_entry(items: list[Any], id_key: str, item_id: str, path: str) -> dict[str, Any]:
    entry = _find_entry(items, id_key, item_id)
    if entry is None:
        raise KeyError(f"Unknown {id_key} '{item_id}' in {path}")
    return entry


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


def _validate_and_hash_frames(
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


class BehaviorLedger:
    """Manages persistence, provenance, observations, and judge verdicts for `behaviors.json`."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self.anchor_dir = os.path.dirname(self.path)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Serialize read-modify-write operations on `behaviors.json` across threads and processes."""
        with locked_file(self.path):
            yield

    @contextmanager
    def _transaction_with_sibling_map(self) -> Iterator[str | None]:
        """Acquire `behaviors.json` and any existing sibling `exploration_map.json` in canonical lock order."""
        map_path = os.path.join(self.anchor_dir, "exploration_map.json")
        if os.path.isfile(map_path):
            with locked_files(self.path, map_path):
                yield map_path
        else:
            with locked_file(self.path):
                yield None

    def init(self, *, force_reset: bool = False) -> dict[str, Any]:
        """Initialize `<session_dir>/behaviors.json` (idempotent unless `force_reset=True`)."""
        with self.transaction():
            return _init_ledger_file(
                self.path, "behaviors", BEHAVIORS_SCHEMA_VERSION, force_reset=force_reset, overwrite_version=True,
            )

    @staticmethod
    def observation_fingerprint(beh: dict[str, Any]) -> str:
        """Compute deterministic fingerprint of a behavior's current blind app observation."""
        obs = beh.get("app_observation")
        if not isinstance(obs, dict):
            return ""
        payload = {
            "then_app": str(obs.get("then_app") or "").strip(),
            "frame_sha256s": [str(h) for h in (obs.get("frame_sha256s") or [])],
        }
        return sha256_text(json.dumps(payload, sort_keys=True))

    def _reconcile_sibling_map_edges(
        self, edge_ids: set[str], behaviors: list[dict[str, Any]],
        *, moved_behavior_id: str | None = None, new_edge_id: str | None = None,
        locked_map_path: str | None = None,
    ) -> None:
        """Reconcile reverse references and downgrade `passed` edges in sibling `exploration_map.json`."""
        clean_eids = {str(eid or "").strip() for eid in edge_ids if str(eid or "").strip()}
        map_path = locked_map_path
        if not map_path or not os.path.isfile(map_path):
            return

        beh_by_id = {
            str(b.get("behavior_id") or ""): b
            for b in behaviors
            if isinstance(b, dict) and b.get("behavior_id")
        }
        beh_by_edge: dict[str, list[dict[str, Any]]] = {}
        for b in beh_by_id.values():
            b_eid = str(b.get("edge_id") or "").strip()
            if b_eid:
                beh_by_edge.setdefault(b_eid, []).append(b)

        map_data = load_json(map_path)
        changed = False
        for edge in map_data.get("edges") or []:
            if not isinstance(edge, dict):
                continue
            eid = str(edge.get("id") or "")
            raw_bids = [str(bid) for bid in (edge.get("behavior_ids") or []) if str(bid)]
            stale_move_ref = False
            if moved_behavior_id and new_edge_id and eid != new_edge_id and moved_behavior_id in raw_bids:
                edge["behavior_ids"] = [bid for bid in raw_bids if bid != moved_behavior_id]
                raw_bids = list(edge["behavior_ids"])
                stale_move_ref = True
                changed = True

            # Check every edge explicitly impacted, or referencing any non-implemented/moved behavior.
            linked: list[dict[str, Any]] = list(beh_by_edge.get(eid) or [])
            seen = {str(b.get("behavior_id") or "") for b in linked}
            for bid in raw_bids:
                b = beh_by_id.get(bid)
                if b is not None and bid not in seen:
                    linked.append(b)
                    seen.add(bid)

            has_unimplemented = any(str(b.get("status") or "pending") != "implemented" for b in linked)
            if edge.get("status") == "passed" and (
                stale_move_ref or (has_unimplemented and (eid in clean_eids or any(bid in beh_by_id for bid in raw_bids)))
            ):
                edge["status"] = "pending"
                changed = True
        if changed:
            map_data["updated_at"] = utc_now_iso()
            save_json(map_path, map_data)

    def upsert(
        self, *, behavior_id: str, edge_id: str, title: str, given: str, when: str, then_source: str,
        environment: dict[str, Any] | None = None, dataset_id: str | None = None,
        source_frames: list[str] | None = None, motion_summary: str = "", source_fingerprint: str = "",
    ) -> dict[str, Any]:
        """Insert or update an observed BDD behavior grounded in an `exploration_map.json` edge."""
        bid = validate_slug(behavior_id, "behavior_id")
        eid = validate_slug(edge_id, "edge_id")
        if environment is not None and not isinstance(environment, dict):
            raise ValueError("environment must be a JSON object when provided.")

        env_dict = dict(environment or {})
        ds_id = (str(dataset_id).strip() if dataset_id is not None else "") or None

        clean_title = PlainTextValidator.validate(title, "title")
        clean_given = PlainTextValidator.validate(given, "given")
        clean_when = PlainTextValidator.validate(when, "when")
        clean_then = PlainTextValidator.validate(then_source, "then_source")
        clean_motion = PlainTextValidator.validate(motion_summary, "motion_summary", allow_empty=True)

        validated_frames, frame_sha256s = _validate_and_hash_frames(
            source_frames, self.anchor_dir, field_name="source_frames", require_existing=False,
            empty_error="Behaviors require at least one image in source_frames.",
        )

        explicit_fp = source_fingerprint.strip()
        if explicit_fp:
            computed_fp = explicit_fp
        else:
            fp_payload = {
                "edge_id": eid, "environment": env_dict, "dataset_id": ds_id,
                "given": clean_given, "when": clean_when, "then_source": clean_then,
                "motion_summary": clean_motion, "frame_sha256s": frame_sha256s,
            }
            computed_fp = sha256_text(json.dumps(fp_payload, sort_keys=True))

        evidence = {
            "frames": validated_frames, "frame_sha256s": frame_sha256s,
            "motion_summary": clean_motion, "fingerprint": computed_fp,
        }

        with self._transaction_with_sibling_map() as locked_map:
            data, behaviors = _load_or_init_ledger(self.path, "behaviors", BEHAVIORS_SCHEMA_VERSION, overwrite_version=True)
            now = utc_now_iso()
            entry = _find_entry(behaviors, "behavior_id", bid)
            affected_edges: set[str] = {eid}
            if entry is None:
                entry = {
                    "behavior_id": bid, "app_observation": None, "status": "pending",
                    "behavior_revision": 1,
                    "verdict_note": "", "annotations": [], "judges": [], "created_at": now,
                }
                behaviors.append(entry)
            else:
                prev_edge = str(entry.get("edge_id") or "").strip()
                if prev_edge:
                    affected_edges.add(prev_edge)
                prev_src = entry.get("source_evidence") or {}
                prev_fp = str(prev_src.get("fingerprint") or "")
                prev_content = (
                    entry.get("edge_id"), entry.get("environment"), entry.get("dataset_id"),
                    entry.get("title"), entry.get("given"), entry.get("when"), entry.get("then_source"),
                    prev_src.get("motion_summary"), list(prev_src.get("frame_sha256s") or []),
                )
                new_content = (
                    eid, env_dict, ds_id, clean_title, clean_given, clean_when, clean_then,
                    clean_motion, frame_sha256s,
                )
                if (prev_fp and prev_fp != computed_fp) or prev_content != new_content:
                    entry.update({
                        "status": "pending",
                        "behavior_revision": int(entry.get("behavior_revision") or 0) + 1,
                        "app_observation": None, "judges": [], "annotations": [], "verdict_note": "",
                    })
                    entry.pop("review_state", None)
                    entry.pop("manual_override", None)

            entry.update({
                "edge_id": eid, "environment": env_dict, "dataset_id": ds_id, "title": clean_title,
                "given": clean_given, "when": clean_when, "then_source": clean_then,
                "source_evidence": evidence, "updated_at": now,
            })
            data["schema_version"] = BEHAVIORS_SCHEMA_VERSION
            data["updated_at"] = now
            save_json(self.path, data)
            self._reconcile_sibling_map_edges(
                affected_edges, behaviors, moved_behavior_id=bid, new_edge_id=eid, locked_map_path=locked_map
            )
            return entry

    def record_app_observation(
        self, *, behavior_id: str, then_app: str, app_frames: list[str] | None = None,
        observer_id: str = "blind-app-observer",
    ) -> dict[str, Any]:
        """Record what a blind observer saw on the destination product for `behavior_id`."""
        bid = validate_slug(behavior_id, "behavior_id")
        clean_then_app = PlainTextValidator.validate(then_app, "then_app")
        validated_frames, frame_sha256s = _validate_and_hash_frames(
            app_frames, self.anchor_dir, field_name="app_frames", require_existing=True,
            empty_error="record_app_observation requires at least one verified image in app_frames.",
        )

        with self._transaction_with_sibling_map() as locked_map:
            data = load_json(self.path)
            item = _require_entry(data.get("behaviors") or [], "behavior_id", bid, self.path)
            prev_obs = item.get("app_observation")
            observation_changed = (
                not isinstance(prev_obs, dict)
                or str(prev_obs.get("then_app") or "") != clean_then_app
                or list(prev_obs.get("frame_sha256s") or []) != frame_sha256s
            )
            now = utc_now_iso()
            item["app_observation"] = {
                "then_app": clean_then_app, "frames": validated_frames, "frame_sha256s": frame_sha256s,
                "observer_id": observer_id.strip() or "blind-app-observer", "observed_at": now,
            }
            if observation_changed:
                item["status"] = "pending"
                item["behavior_revision"] = int(item.get("behavior_revision") or 0) + 1
                item["verdict_note"] = ""
                item["judges"] = []
                item["annotations"] = []
                item.pop("review_state", None)
                item.pop("manual_override", None)
            item["updated_at"] = now
            data["updated_at"] = now
            save_json(self.path, data)
            if item.get("edge_id"):
                self._reconcile_sibling_map_edges(
                    {str(item["edge_id"])}, data.get("behaviors") or [], locked_map_path=locked_map
                )
            return item

    def record_verdict(
        self, *, behavior_id: str, status: str, verdict_note: str = "", judges: list[dict[str, Any]] | None = None,
        annotations: list[dict[str, Any]] | None = None, review_state: dict[str, Any] | None = None,
        clear_app_observation: bool = False, _internal_verified_reconcile: bool = False,
    ) -> dict[str, Any]:
        """Record judge verdict for `behavior_id`, guarding `implemented`/`under_review` behind verified reconcile."""
        bid = validate_slug(behavior_id, "behavior_id")
        normalized_status = status.strip().lower()
        if normalized_status not in VALID_BEHAVIOR_STATUSES:
            raise ValueError(f"status '{status}' must be one of {VALID_BEHAVIOR_STATUSES}")
        if normalized_status in ("implemented", "under_review") and not _internal_verified_reconcile:
            raise ValueError(
                f"Direct mutation to status='{normalized_status}' is forbidden; run autorefine.py audit reconcile "
                "after a prepared job, blind app observation, and two independent judges."
            )

        with self._transaction_with_sibling_map() as locked_map:
            data = load_json(self.path)
            item = _require_entry(data.get("behaviors") or [], "behavior_id", bid, self.path)
            now = utc_now_iso()
            item["status"] = normalized_status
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
                    for j in judges if isinstance(j, dict)
                ]
            if annotations is not None:
                item["annotations"] = [ann for ann in annotations if isinstance(ann, dict)]
            if review_state is not None:
                item["review_state"] = review_state
            if not _internal_verified_reconcile:
                item["behavior_revision"] = int(item.get("behavior_revision") or 0) + 1
                item["manual_override"] = {
                    "overridden_at": now,
                    "observation_fingerprint": self.observation_fingerprint(item),
                }
                if review_state is None:
                    prev_rs = item.get("review_state") if isinstance(item.get("review_state"), dict) else {}
                    if prev_rs.get("evidence_revision") or prev_rs.get("attempt_token"):
                        item["review_state"] = {
                            "state": "manually_overridden",
                            "attempt_token": prev_rs.get("attempt_token"),
                            "evidence_revision": prev_rs.get("evidence_revision"),
                            "overridden_at": now,
                        }
                    else:
                        item.pop("review_state", None)
                if judges is None:
                    item["judges"] = []
            else:
                item.pop("manual_override", None)

            item["updated_at"] = now
            data["updated_at"] = now
            save_json(self.path, data)
            if not _internal_verified_reconcile and item.get("edge_id"):
                self._reconcile_sibling_map_edges(
                    {str(item["edge_id"])}, data.get("behaviors") or [], locked_map_path=locked_map
                )
            return item

    @classmethod
    def summarize_data(cls, data: dict[str, Any] | None, *, source_label: str = "behaviors.json") -> dict[str, Any] | None:
        """Summarize an in-memory `behaviors.json` payload without rereading disk."""
        if data is None:
            return None
        raw_list = data.get("behaviors")
        if not isinstance(raw_list, list):
            raise ValueError(f"Malformed behaviors.json at {source_label}: 'behaviors' must be a list.")

        counts = {status: 0 for status in VALID_BEHAVIOR_STATUSES}
        missing_list: list[dict[str, Any]] = []
        judged_pairs = 0
        initial_agreements = 0

        for idx, entry in enumerate(raw_list):
            if not isinstance(entry, dict) or not str(entry.get("behavior_id") or "").strip():
                raise ValueError(f"Malformed behavior entry at index {idx} in {source_label}.")
            status = str(entry.get("status") or "pending").lower()
            if status not in VALID_BEHAVIOR_STATUSES:
                raise ValueError(f"Invalid status '{status}' on behavior '{entry.get('behavior_id')}' in {source_label}.")
            counts[status] += 1
            if status != "implemented":
                missing_list.append({
                    "behavior_id": str(entry.get("behavior_id") or ""), "edge_id": str(entry.get("edge_id") or ""),
                    "title": str(entry.get("title") or ""), "given": str(entry.get("given") or ""),
                    "when": str(entry.get("when") or ""), "then_source": str(entry.get("then_source") or ""),
                    "environment": dict(entry.get("environment") or {}), "dataset_id": entry.get("dataset_id"),
                    "status": status, "verdict_note": str(entry.get("verdict_note") or ""),
                })

            judges = [j for j in (entry.get("judges") or []) if isinstance(j, dict) and j.get("verdict")]
            if len(judges) >= 2:
                judged_pairs += 1
                if str(judges[0].get("verdict")).lower() == str(judges[1].get("verdict")).lower():
                    initial_agreements += 1

        total = len(raw_list)
        agreement_rate = round(initial_agreements / judged_pairs, 4) if judged_pairs > 0 else None
        return {
            "schema_version": int(data.get("schema_version") or BEHAVIORS_SCHEMA_VERSION),
            "total": total, "by_status": counts, "implemented_count": counts["implemented"],
            "remaining_count": total - counts["implemented"],
            "all_implemented": total > 0 and counts["implemented"] == total,
            "missing_behaviors": missing_list,
            "judge_agreement": {
                "judged_with_two_judges": judged_pairs,
                "initial_agreements": initial_agreements,
                "agreement_rate": agreement_rate,
            },
        }

    def summarize(self) -> dict[str, Any] | None:
        """Summarize behavior implementation progress and two-judge agreement rate."""
        if not os.path.isfile(self.path):
            return None
        return self.summarize_data(load_json(self.path), source_label=self.path)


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
            return _init_ledger_file(self.path, "defects", DEFECTS_SCHEMA_VERSION, force_reset=force_reset)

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
            data, defects = _load_or_init_ledger(self.path, "defects", DEFECTS_SCHEMA_VERSION)
            existing = _find_entry(defects, "defect_id", did)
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
validate_defect_status_transition = DefectLedger.validate_status_transition


def init_behaviors_file(behaviors_path: str, *, force_reset: bool = False) -> dict[str, Any]:
    return BehaviorLedger(behaviors_path).init(force_reset=force_reset)


def upsert_behavior(
    behaviors_path: str, *, behavior_id: str, edge_id: str, title: str, given: str, when: str, then_source: str,
    environment: dict[str, Any] | None = None, dataset_id: str | None = None,
    source_frames: list[str] | None = None, motion_summary: str = "", source_fingerprint: str = "",
) -> dict[str, Any]:
    return BehaviorLedger(behaviors_path).upsert(
        behavior_id=behavior_id, edge_id=edge_id, title=title, given=given, when=when, then_source=then_source,
        environment=environment, dataset_id=dataset_id, source_frames=source_frames,
        motion_summary=motion_summary, source_fingerprint=source_fingerprint,
    )


def record_app_observation(
    behaviors_path: str, *, behavior_id: str, then_app: str, app_frames: list[str] | None = None,
    observer_id: str = "blind-app-observer",
) -> dict[str, Any]:
    return BehaviorLedger(behaviors_path).record_app_observation(
        behavior_id=behavior_id, then_app=then_app, app_frames=app_frames, observer_id=observer_id,
    )


def record_behavior_verdict(
    behaviors_path: str, *, behavior_id: str, status: str, verdict_note: str = "",
    judges: list[dict[str, Any]] | None = None, annotations: list[dict[str, Any]] | None = None,
    review_state: dict[str, Any] | None = None, clear_app_observation: bool = False,
    _internal_verified_reconcile: bool = False,
) -> dict[str, Any]:
    return BehaviorLedger(behaviors_path).record_verdict(
        behavior_id=behavior_id, status=status, verdict_note=verdict_note, judges=judges,
        annotations=annotations, review_state=review_state, clear_app_observation=clear_app_observation,
        _internal_verified_reconcile=_internal_verified_reconcile,
    )


def summarize_behaviors(behaviors_path: str) -> dict[str, Any] | None:
    return BehaviorLedger(behaviors_path).summarize()


summarize_behaviors_data = BehaviorLedger.summarize_data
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
# CLI subcommand handlers (`autorefine.py behaviors ...` & `defects ...`)
# ---------------------------------------------------------------------------

import argparse
import json
import os
import sys
from typing import Any



def _resolve_behaviors_path(args: argparse.Namespace) -> str:
    if getattr(args, "behaviors", None):
        return os.path.abspath(args.behaviors)
    return os.path.abspath(os.path.join(args.session_dir, "behaviors.json"))


def _beh_parse_json_object(raw: str | None, flag_name: str) -> dict[str, Any] | None:
    if raw is None or not raw.strip():
        return None
    stripped = raw.strip()
    parsed = json.load(open(stripped, "r", encoding="utf-8")) if os.path.isfile(stripped) else json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must decode to a JSON object.")
    return parsed


def _beh_cmd_init(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    payload = init_behaviors_file(path, force_reset=args.force_reset)
    print(json.dumps({"behaviors_path": path, **payload}, indent=2))
    return 0


def _beh_cmd_upsert(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    frames = [f.strip() for f in (args.source_frames or "").split(",") if f.strip()]
    entry = upsert_behavior(
        path,
        behavior_id=args.behavior_id,
        edge_id=args.edge_id,
        title=args.title,
        given=args.given,
        when=args.when,
        then_source=args.then_source,
        environment=_beh_parse_json_object(args.environment_json, "--environment-json"),
        dataset_id=args.dataset_id,
        source_frames=frames,
        motion_summary=args.motion_summary,
        source_fingerprint=args.source_fingerprint,
    )
    print(json.dumps(entry, indent=2))
    return 0


def _beh_cmd_record_app_obs(args: argparse.Namespace) -> int:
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


def _beh_cmd_record_verdict(args: argparse.Namespace) -> int:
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


def _beh_cmd_summarize(args: argparse.Namespace) -> int:
    path = _resolve_behaviors_path(args)
    summary = summarize_behaviors(path)
    if summary is None:
        print(json.dumps({"present": False, "behaviors_path": path}, indent=2))
        return 0
    print(json.dumps({"present": True, "behaviors_path": path, **summary}, indent=2))
    return 0


def build_behaviors_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autorefine.py behaviors", description="Manage observed BDD behaviors in <session_dir>/behaviors.json.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize <session_dir>/behaviors.json.")
    p_init.add_argument("--session-dir", default=".")
    p_init.add_argument("--behaviors", default=None)
    p_init.add_argument("--force-reset", action="store_true")
    p_init.set_defaults(func=_beh_cmd_init)

    p_up = sub.add_parser("upsert", help="Add or update an observed BDD behavior.")
    p_up.add_argument("--session-dir", default=".")
    p_up.add_argument("--behaviors", default=None)
    p_up.add_argument("--behavior-id", required=True)
    p_up.add_argument("--edge-id", required=True)
    p_up.add_argument("--title", required=True)
    p_up.add_argument("--given", required=True)
    p_up.add_argument("--when", required=True)
    p_up.add_argument("--then-source", required=True)
    p_up.add_argument("--environment-json", default=None)
    p_up.add_argument("--dataset-id", default=None)
    p_up.add_argument("--source-frames", required=True, help="Comma-separated captured source frame paths.")
    p_up.add_argument("--motion-summary", default="")
    p_up.add_argument("--source-fingerprint", default="")
    p_up.set_defaults(func=_beh_cmd_upsert)

    p_obs = sub.add_parser("record-app-observation", help="Record blind destination observation.")
    p_obs.add_argument("--session-dir", default=".")
    p_obs.add_argument("--behaviors", default=None)
    p_obs.add_argument("--behavior-id", required=True)
    p_obs.add_argument("--then-app", required=True)
    p_obs.add_argument("--app-frames", required=True, help="Comma-separated observed app frame paths.")
    p_obs.add_argument("--observer-id", default="blind-app-observer")
    p_obs.set_defaults(func=_beh_cmd_record_app_obs)

    p_ver = sub.add_parser("record-verdict", help="Record non-completing behavior status (pending, missing, unresolved).")
    p_ver.add_argument("--session-dir", default=".")
    p_ver.add_argument("--behaviors", default=None)
    p_ver.add_argument("--behavior-id", required=True)
    p_ver.add_argument("--status", choices=list(CLI_MUTABLE_BEHAVIOR_STATUSES), required=True)
    p_ver.add_argument("--note", default="")
    p_ver.add_argument("--judges-json", default=None)
    p_ver.set_defaults(func=_beh_cmd_record_verdict)

    p_sum = sub.add_parser("summarize", help="Print JSON summary of observed behaviors and judge agreement.")
    p_sum.add_argument("--session-dir", default=".")
    p_sum.add_argument("--behaviors", default=None)
    p_sum.set_defaults(func=_beh_cmd_summarize)

    return parser


def behaviors_cli_main(argv: list[str] | None = None) -> int:
    args = build_behaviors_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

import argparse
import json
import os
import sys
from typing import Any



def _resolve_defects_path(args: argparse.Namespace) -> str:
    if getattr(args, "defects", None):
        return os.path.abspath(args.defects)
    return os.path.abspath(os.path.join(args.session_dir, "defects.json"))


def _def_parse_json_list(raw: str | None, flag_name: str) -> list[Any] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return []
    parsed = json.load(open(stripped, "r", encoding="utf-8")) if os.path.isfile(stripped) else json.loads(stripped)
    if not isinstance(parsed, list):
        raise ValueError(f"{flag_name} must decode to a JSON array.")
    return parsed


def _def_split_csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [x.strip() for x in raw.split(",") if x.strip()]


def _def_cmd_init(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    payload = init_defects_file(path, force_reset=args.force_reset)
    print(json.dumps({"defects_path": path, **payload}, indent=2))
    return 0


def _def_cmd_record(args: argparse.Namespace) -> int:
    path = _resolve_defects_path(args)
    wc_json = _def_parse_json_list(args.what_changed_json, "--what-changed-json")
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
        node_ids=_def_split_csv(args.node_ids),
        edge_ids=_def_split_csv(args.edge_ids),
        behavior_ids=_def_split_csv(args.behavior_ids),
        source_frame=args.source_frame,
        source_note=args.source_note,
        before_frame=args.before_frame,
        before_video=args.before_video,
        before_start=args.before_start,
        before_end=args.before_end,
        before_run=args.before_run,
        before_note=args.before_note,
        before_annotations=_def_parse_json_list(args.before_annotations_json, "--before-annotations-json"),
        after_frame=args.after_frame,
        after_video=args.after_video,
        after_start=args.after_start,
        after_end=args.after_end,
        after_run=args.after_run,
        after_note=args.after_note,
        after_annotations=_def_parse_json_list(args.after_annotations_json, "--after-annotations-json"),
        annotations=_def_parse_json_list(args.annotations_json, "--annotations-json"),
        what_changed=wc_items,
        fix_summary=args.fix_summary,
        changed_files=_def_split_csv(args.changed_files),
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
    parser = argparse.ArgumentParser(prog="autorefine.py defects", description="Manage standalone defects in <session_dir>/defects.json.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize <session_dir>/defects.json.")
    p_init.add_argument("--session-dir", default=".")
    p_init.add_argument("--defects", default=None)
    p_init.add_argument("--force-reset", action="store_true")
    p_init.set_defaults(func=_def_cmd_init)

    p_rec = sub.add_parser("record", help="Create or update a defect with before/after evidence.")
    p_rec.add_argument("--session-dir", default=".")
    p_rec.add_argument("--defects", default=None)
    p_rec.add_argument("--defect-id", required=True)
    p_rec.add_argument("--title", default=None)
    p_rec.add_argument("--category", default=None, choices=list(VALID_DEFECT_CATEGORIES))
    p_rec.add_argument("--severity", default=None, choices=list(VALID_DEFECT_SEVERITIES))
    p_rec.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES))
    p_rec.add_argument("--node-ids", default=None, help="Comma-separated state node IDs.")
    p_rec.add_argument("--edge-ids", default=None, help="Comma-separated edge IDs.")
    p_rec.add_argument("--behavior-ids", default=None, help="Comma-separated behavior IDs.")
    p_rec.add_argument("--source-frame", default=None)
    p_rec.add_argument("--source-note", default=None)
    p_rec.add_argument("--before-frame", default=None)
    p_rec.add_argument("--before-video", default=None)
    p_rec.add_argument("--before-start", type=float, default=None)
    p_rec.add_argument("--before-end", type=float, default=None)
    p_rec.add_argument("--before-run", default=None)
    p_rec.add_argument("--before-note", default=None)
    p_rec.add_argument("--before-annotations-json", default=None)
    p_rec.add_argument("--after-frame", default=None)
    p_rec.add_argument("--after-video", default=None)
    p_rec.add_argument("--after-start", type=float, default=None)
    p_rec.add_argument("--after-end", type=float, default=None)
    p_rec.add_argument("--after-run", default=None)
    p_rec.add_argument("--after-note", default=None)
    p_rec.add_argument("--after-annotations-json", default=None)
    p_rec.add_argument("--annotations-json", default=None)
    p_rec.add_argument("--what-changed", action="append", default=None)
    p_rec.add_argument("--what-changed-json", default=None)
    p_rec.add_argument("--fix-summary", default=None)
    p_rec.add_argument("--changed-files", default=None)
    p_rec.add_argument("--round-id", default=None)
    p_rec.add_argument("--wave", type=int, default=None)
    p_rec.add_argument("--overwrite-before", action="store_true")
    p_rec.set_defaults(func=_def_cmd_record)

    p_list = sub.add_parser("list", help="List tracked defects.")
    p_list.add_argument("--session-dir", default=".")
    p_list.add_argument("--defects", default=None)
    p_list.add_argument("--status", default=None, choices=list(VALID_DEFECT_STATUSES))
    p_list.set_defaults(func=_def_cmd_list)

    p_sum = sub.add_parser("summarize", help="Summarize defect counts and open items.")
    p_sum.add_argument("--session-dir", default=".")
    p_sum.add_argument("--defects", default=None)
    p_sum.set_defaults(func=_def_cmd_summarize)

    return parser


def defects_cli_main(argv: list[str] | None = None) -> int:
    args = build_defects_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
