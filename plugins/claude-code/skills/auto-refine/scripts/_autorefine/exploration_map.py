"""Exploration state graph v3 schema, embedded edge behaviors, validation, and summary (Layer 2)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import deque
from typing import Any

from _autorefine.primitives import (
    add_command, load_json, locked_file, parse_json_argument, save_json, sha256_text, split_optional_csv, utc_now_iso, validate_slug,
)
from _autorefine.ledgers import PlainTextValidator, load_defects, summarize_defects_data, validate_and_hash_frames

MAP_SCHEMA_VERSION = 3
ENTRY_NODE_ID = "entry"
VALID_NODE_KINDS = ("entry", "state")
VALID_EDGE_KINDS = ("launch", "ui_action", "environment_change", "dataset_change")
VALID_EDGE_STATUSES = ("pending", "in_progress", "passed", "deferred", "skipped")
VALID_SURFACE_KINDS = ("accessibility", "responder_chain", "keyboard", "menu", "gesture", "dom", "runtime")
REVIEW_GOALS = ("build", "sync", "refine")
QUALITY_TYPES = ("interaction_check", "visual_check", "continuity_check")
QUALITY_STATUSES = ("pending", "under_review", "PASS", "FAIL", "unresolved")
VALID_BEHAVIOR_STATUSES = ("pending", "under_review", "implemented", "missing", "unresolved")
CLI_MUTABLE_BEHAVIOR_STATUSES = ("pending", "missing", "unresolved")
SCREEN_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_CAPTURE_SLOTS = ("source_capture", "initial_capture", "final_capture")
_UNSET: Any = object()


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _find_by_id(items: Any, item_id: str, label: str) -> dict[str, Any]:
    for item in items or []:
        if isinstance(item, dict) and item.get("id") == item_id:
            return item
    raise KeyError(f"Exploration {label} not found: {item_id}")


def _edge_invariant_errors(
    eid: str, kind: str, from_node: str, to_node: str, delta: Any, dataset_id: Any,
) -> list[str]:
    errs: list[str] = []
    if kind == "launch":
        if from_node != ENTRY_NODE_ID:
            errs.append(f"Launch edge '{eid}' must start at '{ENTRY_NODE_ID}' (got '{from_node}').")
        if to_node == ENTRY_NODE_ID:
            errs.append(f"Launch edge '{eid}' cannot target '{ENTRY_NODE_ID}'.")
    elif from_node == ENTRY_NODE_ID or to_node == ENTRY_NODE_ID:
        errs.append(f"Edge '{eid}' (kind='{kind}') cannot connect directly to virtual '{ENTRY_NODE_ID}'.")

    if kind == "environment_change" and (not isinstance(delta, dict) or not delta):
        errs.append(f"Edge '{eid}' (kind='environment_change') requires a non-empty 'delta' object.")
    if kind == "dataset_change" and not str(dataset_id or "").strip():
        errs.append(f"Edge '{eid}' (kind='dataset_change') requires a non-empty 'dataset_id'.")
    return errs


def _validate_slug_unique(item: Any, field: str, seen: Any, dup_label: str, errors: list[str]) -> str | None:
    if not isinstance(item, dict):
        errors.append(f"{field.split('.')[0]} must be an object.")
        return None
    try:
        slug_id = validate_slug(str(item.get("id") or "").strip(), field)
    except ValueError as exc:
        errors.append(str(exc))
        return None
    if slug_id in seen:
        errors.append(f"Duplicate {dup_label} '{slug_id}' in {dup_label.split()[0]}s[].")
        return None
    return slug_id


def _open_defects_by_edge(defects_list: list[dict[str, Any]] | None) -> dict[str, list[str]]:
    by_edge: dict[str, list[str]] = {}
    for defect in defects_list or []:
        if isinstance(defect, dict) and str(defect.get("status") or "open").lower() == "open":
            defect_id = str(defect.get("defect_id") or "<unknown>")
            for eid in defect.get("edge_ids") or []:
                by_edge.setdefault(str(eid), []).append(defect_id)
    return by_edge


def _node_index(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(n["id"]): n for n in (data.get("nodes") or []) if isinstance(n, dict) and n.get("id")}


def _invalidate_behavior_review(behavior: dict[str, Any]) -> None:
    """Invalidate the prior review while letting the caller choose which observation to keep."""
    behavior.update({
        "status": "pending", "behavior_revision": int(behavior.get("behavior_revision") or 0) + 1,
        "verdict_note": "", "judges": [], "annotations": [],
    })
    behavior.pop("review_state", None)
    behavior.pop("manual_override", None)


def requires_fidelity(edge: dict[str, Any]) -> bool:
    """Legacy source behaviors are explicit comparisons unless the goal changes to refinement."""
    goal = edge.get("review", {}).get("goal")
    return goal in ("build", "sync") if goal else bool(edge.get("behaviors"))


def quality_complete(edge: dict[str, Any]) -> bool:
    """An assigned review stays open until every required destination check passes."""
    if "review" not in edge:
        return True
    checks = edge["review"].get("checks", [])
    return bool(checks) and all(c.get("status") == "PASS" for c in checks)


def _node_context_for_edge(node_map: dict[str, dict[str, Any]], edge: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    to_node = node_map.get(str(edge.get("to") or ""))
    from_node = node_map.get(str(edge.get("from") or ""))
    ref_node = to_node if (isinstance(to_node, dict) and to_node.get("kind") != "entry") else from_node
    if not isinstance(ref_node, dict) or ref_node.get("kind") == "entry":
        return {}, None
    env = dict(ref_node.get("environment") or {}) if isinstance(ref_node.get("environment"), dict) else {}
    raw_ds = ref_node.get("dataset_id")
    ds_id = (str(raw_ds).strip() if raw_ds is not None else "") or None
    return env, ds_id


def _enrich_behavior(
    beh: dict[str, Any], edge: dict[str, Any], node_map: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    env, ds_id = _node_context_for_edge(node_map, edge)
    return {
        **beh,
        "edge_id": str(edge.get("id") or ""),
        "environment": env,
        "dataset_id": ds_id,
    }


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class CaptureRef:
    """Normalizes and extracts frame paths from string or structured capture references."""

    @classmethod
    def normalize(cls, raw: Any) -> str | dict[str, Any] | None:
        """Normalize a capture reference (string path or structured capture span object)."""
        if raw is None:
            return None
        if isinstance(raw, str):
            return raw.strip() or None
        if not isinstance(raw, dict):
            raise ValueError("Capture reference must be a file path string or structured capture object.")

        frames = [str(f).strip() for f in (raw.get("frames") or []) if str(f).strip()]
        settled = str(raw.get("settled_frame") or "").strip()
        if not settled and frames:
            settled = frames[-1]
        if settled and not frames:
            frames = [settled]

        span: dict[str, Any] = {}
        for key in ("run_dir", "case_id", "video", "note"):
            if raw.get(key):
                span[key] = str(raw[key]).strip()
        if frames:
            span["frames"] = frames
        if settled:
            span["settled_frame"] = settled
        for key in ("clip_start_sec", "clip_end_sec"):
            if raw.get(key) is not None:
                span[key] = float(raw[key])
        return span or None

    @classmethod
    def extract_frames(cls, capture: Any) -> list[str]:
        """Return ordered frame paths from a capture string or structured capture span."""
        if isinstance(capture, str):
            cleaned = capture.strip()
            return [cleaned] if cleaned else []
        if isinstance(capture, dict):
            frames = [str(f).strip() for f in (capture.get("frames") or []) if str(f).strip()]
            if frames:
                return frames
            settled = str(capture.get("settled_frame") or capture.get("frame") or "").strip()
            if settled:
                return [settled]
        return []

    @classmethod
    def extract_settled_frame(cls, capture: Any) -> str | None:
        """Return the representative settled frame path from a capture string or structured span."""
        if isinstance(capture, dict):
            settled = str(capture.get("settled_frame") or capture.get("frame") or "").strip()
            if settled:
                return settled
        frames = cls.extract_frames(capture)
        return frames[-1] if frames else None


class ExplorationMap:
    """Manages `exploration_map.json` v3 schema mutations, embedded behaviors, validation, and summaries."""

    def __init__(self, path: str) -> None:
        self.path = os.path.abspath(path)
        self.session_dir = os.path.dirname(self.path)

    @classmethod
    def validate_screen_id(cls, raw: str | None, field_name: str = "screen") -> str:
        """Validate and return a canonical lowercase ASCII screen slug."""
        sid = str(raw or "").strip()
        if not sid or not SCREEN_ID_RE.match(sid):
            raise ValueError(
                f"Invalid {field_name} {raw!r}; expected canonical lowercase slug matching ^[a-z][a-z0-9_-]*$."
            )
        return sid

    @classmethod
    def normalize_surface(cls, raw: Any) -> dict[str, str] | None:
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

    @classmethod
    def find_node(cls, data: dict[str, Any], node_id: str) -> dict[str, Any]:
        """Locate a node by `id` or raise KeyError."""
        return _find_by_id(data.get("nodes"), node_id, "node")

    @classmethod
    def find_edge(cls, data: dict[str, Any], edge_id: str) -> dict[str, Any]:
        """Locate an edge by `id` or raise KeyError."""
        return _find_by_id(data.get("edges"), edge_id, "edge")

    @classmethod
    def find_behavior(cls, data: dict[str, Any], behavior_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Locate an embedded behavior by `behavior_id` across all edges, returning `(edge, behavior)`."""
        for edge in data.get("edges") or []:
            if not isinstance(edge, dict):
                continue
            for beh in edge.get("behaviors") or []:
                if isinstance(beh, dict) and beh.get("behavior_id") == behavior_id:
                    return edge, beh
        raise KeyError(f"Unknown behavior_id '{behavior_id}' in exploration_map.json")

    @classmethod
    def iter_behaviors(cls, data: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Flatten embedded edge behaviors with derived `edge_id`, `environment`, and `dataset_id`."""
        if not isinstance(data, dict):
            return []
        node_map = _node_index(data)
        out: list[dict[str, Any]] = []
        edges = data.get("edges")
        if edges is None:
            return out
        if not isinstance(edges, list):
            raise ValueError("Malformed exploration_map.json: 'edges' must be a list.")
        for edge in edges:
            if not isinstance(edge, dict):
                continue
            review = edge.get("review", {})
            if not isinstance(review, dict) or (review.get("goal") is not None and review["goal"] not in REVIEW_GOALS):
                raise ValueError(f"Malformed review on edge '{edge.get('id')}'.")
            raw_behs = edge.get("behaviors")
            if raw_behs is None:
                continue
            if not isinstance(raw_behs, list):
                raise ValueError(f"Malformed edge '{edge.get('id')}': 'behaviors' must be a list.")
            if not requires_fidelity(edge):
                continue
            for beh in raw_behs:
                if not isinstance(beh, dict):
                    raise ValueError(f"Malformed behavior entry on edge '{edge.get('id')}': expected object.")
                out.append(_enrich_behavior(beh, edge, node_map))
        return out

    @staticmethod
    def observation_fingerprint(beh: dict[str, Any]) -> str:
        """Compute deterministic fingerprint of the blind observation of a behavior in the destination."""
        obs = beh.get("app_observation")
        if not isinstance(obs, dict):
            return ""
        payload = {
            "then_app": str(obs.get("then_app") or "").strip(),
            "frame_sha256s": [str(h) for h in (obs.get("frame_sha256s") or [])],
        }
        return sha256_text(json.dumps(payload, sort_keys=True))

    @classmethod
    def reachable_from_entry(cls, data: dict[str, Any], *, exclude_edge_id: str | None = None) -> set[str]:
        """Return all node IDs forward-reachable from the permanent virtual `entry` node."""
        adjacency: dict[str, set[str]] = {}
        for edge in data.get("edges") or []:
            if not isinstance(edge, dict):
                continue
            if exclude_edge_id is not None and edge.get("id") == exclude_edge_id:
                continue
            from_node = str(edge.get("from") or "").strip()
            to_node = str(edge.get("to") or "").strip()
            if from_node and to_node:
                adjacency.setdefault(from_node, set()).add(to_node)

        visited = {ENTRY_NODE_ID}
        queue = deque([ENTRY_NODE_ID])
        while queue:
            current = queue.popleft()
            for nxt in adjacency.get(current, ()):
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return visited

    @classmethod
    def _reconcile_edge_status(
        cls, edge: dict[str, Any], open_defect_edges: dict[str, list[str]],
        *, promote: bool, behavior_removed: bool = False,
    ) -> None:
        behaviors = [b for b in (edge.get("behaviors") or []) if isinstance(b, dict)]
        if not behaviors and "review" not in edge:
            if behavior_removed and edge.get("status") == "passed":
                edge["status"] = "pending"
            return

        eid = str(edge.get("id") or "")
        statuses = set()
        if requires_fidelity(edge):
            statuses = {str(b.get("status") or "pending").lower() for b in behaviors} or {"pending"}
        has_open_defect = eid in open_defect_edges

        if statuses <= {"implemented"} and quality_complete(edge) and not has_open_defect and not behavior_removed:
            if promote:
                edge["status"] = "passed"
            return

        if promote:
            checks = edge.get("review", {}).get("checks", [])
            if statuses & {"missing", "unresolved", "under_review"} or any(
                item.get("status") in ("FAIL", "unresolved", "under_review") for item in checks
            ):
                edge["status"] = "in_progress"
            else:
                edge["status"] = "pending"
        elif edge.get("status") == "passed":
            edge["status"] = "pending"

    @classmethod
    def _validate_nodes(
        cls, nodes_raw: Any, errors: list[str],
    ) -> tuple[dict[str, dict[str, Any]], set[str], bool]:
        if not isinstance(nodes_raw, list):
            errors.append("'nodes' must be a list.")
            return {}, set(), False

        node_map: dict[str, dict[str, Any]] = {}
        screens: set[str] = set()
        has_entry = False

        for idx, node in enumerate(nodes_raw):
            nid = _validate_slug_unique(node, f"nodes[{idx}].id", node_map, "node id", errors)
            if nid is None:
                continue
            kind = str(node.get("kind") or "").strip()
            if kind not in VALID_NODE_KINDS:
                errors.append(f"Node '{nid}' has invalid kind {kind!r}; expected one of {VALID_NODE_KINDS}.")
                continue

            if nid == ENTRY_NODE_ID or kind == "entry":
                if nid != ENTRY_NODE_ID or kind != "entry":
                    errors.append(f"Virtual entry node must have id='{ENTRY_NODE_ID}' and kind='entry'.")
                for forbidden in ("screen", "environment", "dataset_id", "entrance_frame"):
                    if node.get(forbidden) is not None:
                        errors.append(f"Virtual entry node '{ENTRY_NODE_ID}' must not set '{forbidden}'.")
                has_entry = True
            else:
                try:
                    screens.add(cls.validate_screen_id(node.get("screen"), f"nodes[{nid}].screen"))
                except ValueError as exc:
                    errors.append(f"Node '{nid}': {exc}")
                if node.get("environment") is not None and not isinstance(node.get("environment"), dict):
                    errors.append(f"Node '{nid}': 'environment' must be a JSON object.")
                for field in ("dataset_id", "entrance_frame"):
                    if node.get(field) is not None and not isinstance(node.get(field), str):
                        errors.append(f"Node '{nid}': '{field}' must be a string or null.")

            node_map[nid] = node

        if not has_entry:
            errors.append(f"Missing permanent virtual entry node {{'id': '{ENTRY_NODE_ID}', 'kind': 'entry'}}.")
        return node_map, screens, has_entry

    @classmethod
    def _validate_edges(
        cls, edges_raw: Any, node_map: dict[str, dict[str, Any]],
        defects_list: list[dict[str, Any]] | None, errors: list[str],
    ) -> set[str]:
        if not isinstance(edges_raw, list):
            errors.append("'edges' must be a list.")
            return set()

        open_defects_by_edge = _open_defects_by_edge(defects_list)
        edge_ids: set[str] = set()
        seen_behavior_ids: set[str] = set()

        for idx, edge in enumerate(edges_raw):
            eid = _validate_slug_unique(edge, f"edges[{idx}].id", edge_ids, "edge id", errors)
            if eid is None:
                continue
            edge_ids.add(eid)

            kind = str(edge.get("kind") or "").strip()
            if kind not in VALID_EDGE_KINDS:
                errors.append(f"Edge '{eid}' has invalid kind {kind!r}; expected one of {VALID_EDGE_KINDS}.")
            status = str(edge.get("status") or "pending").strip()
            if status not in VALID_EDGE_STATUSES:
                errors.append(f"Edge '{eid}' has invalid status {status!r}; expected one of {VALID_EDGE_STATUSES}.")

            from_node = str(edge.get("from") or "").strip()
            to_node = str(edge.get("to") or "").strip()
            for role, nid in (("from", from_node), ("to", to_node)):
                if nid not in node_map:
                    errors.append(f"Edge '{eid}' references unknown '{role}' node '{nid}'.")
            errors.extend(_edge_invariant_errors(eid, kind, from_node, to_node, edge.get("delta"), edge.get("dataset_id")))

            raw_behaviors = edge.get("behaviors")
            edge_behaviors: list[dict[str, Any]] = []
            if raw_behaviors is not None:
                if not isinstance(raw_behaviors, list):
                    errors.append(f"Edge '{eid}': 'behaviors' must be a list.")
                else:
                    for b_idx, beh in enumerate(raw_behaviors):
                        if not isinstance(beh, dict):
                            errors.append(f"Edge '{eid}': behaviors[{b_idx}] must be an object.")
                            continue
                        try:
                            bid = validate_slug(str(beh.get("behavior_id") or "").strip(), f"edges[{eid}].behaviors[{b_idx}].behavior_id")
                        except ValueError as exc:
                            errors.append(str(exc))
                            continue
                        if bid in seen_behavior_ids:
                            errors.append(f"Duplicate behavior_id '{bid}' across exploration_map.json edges.")
                            continue
                        seen_behavior_ids.add(bid)
                        b_status = str(beh.get("status") or "pending").strip().lower()
                        if b_status not in VALID_BEHAVIOR_STATUSES:
                            errors.append(
                                f"Edge '{eid}' behavior '{bid}' has invalid status {b_status!r}; "
                                f"expected one of {VALID_BEHAVIOR_STATUSES}."
                            )
                        edge_behaviors.append(beh)

            if "review" in edge:
                review = edge["review"]
                if not isinstance(review, dict) or not isinstance(review.get("checks", []), list):
                    errors.append(f"Edge '{eid}' has malformed quality checks.")
                    continue
                if review.get("goal") is not None and review["goal"] not in REVIEW_GOALS:
                    errors.append(f"Edge '{eid}' has an invalid review goal.")
                seen_items = set()
                for check in review.get("checks", []):
                    if (not isinstance(check, dict) or not isinstance(check.get("item_id"), str)
                            or not check["item_id"] or check["item_id"] in seen_items
                            or check.get("check_type") not in QUALITY_TYPES
                            or check.get("status") not in QUALITY_STATUSES):
                        errors.append(f"Edge '{eid}' has an invalid or duplicate quality check.")
                        break
                    seen_items.add(check["item_id"])
                else:
                    if status == "passed" and not quality_complete(edge):
                        errors.append(f"Edge '{eid}' cannot pass with incomplete quality checks.")
            if status == "passed":
                if eid in open_defects_by_edge:
                    errors.append(
                        f"Edge '{eid}' cannot have status='passed' while open defects reference it: "
                        f"{open_defects_by_edge[eid]}."
                    )
                if not requires_fidelity(edge):
                    continue
                if not edge_behaviors:
                    errors.append(f"Edge '{eid}' still requires source behaviors.")
                for beh in edge_behaviors:
                    bid = str(beh.get("behavior_id") or "")
                    b_status = str(beh.get("status") or "pending").strip().lower()
                    if b_status != "implemented":
                        errors.append(
                            f"Edge '{eid}' cannot have status='passed' while behavior '{bid}' "
                            f"has status='{b_status}'."
                        )
        return edge_ids

    @classmethod
    def validate_data(
        cls, data: dict[str, Any], *, defects_list: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Validate `exploration_map.json` v3 invariants, embedded behaviors, and single-root reachability."""
        errors: list[str] = []
        version = data.get("schema_version")
        if version != MAP_SCHEMA_VERSION:
            errors.append(f"Expected schema_version={MAP_SCHEMA_VERSION}, got {version!r}.")
        entry_id = str(data.get("entry_node_id") or "").strip()
        if entry_id != ENTRY_NODE_ID:
            errors.append(f"Expected entry_node_id={ENTRY_NODE_ID!r}, got {entry_id!r}.")

        node_map, screens, has_entry = cls._validate_nodes(data.get("nodes"), errors)
        edge_ids = cls._validate_edges(data.get("edges"), node_map, defects_list, errors)

        reachable = cls.reachable_from_entry(data) if has_entry else set()
        state_node_ids = [nid for nid in node_map if nid != ENTRY_NODE_ID]
        unreachable_nodes = [nid for nid in state_node_ids if nid not in reachable]
        if unreachable_nodes:
            errors.append(f"Unreachable state nodes from '{ENTRY_NODE_ID}': {unreachable_nodes}.")

        dedup_errors = list(dict.fromkeys(errors))
        return {
            "valid": not dedup_errors, "schema_version": version, "entry_node_id": ENTRY_NODE_ID,
            "node_count": len(state_node_ids), "screen_count": len(screens), "edge_count": len(edge_ids),
            "reachable_count": len(reachable - {ENTRY_NODE_ID}), "unreachable_nodes": unreachable_nodes,
            "errors": dedup_errors,
        }

    def _load_defects(self, path: str | None = None) -> list[dict[str, Any]] | None:
        """Keep a missing ledger distinct from an empty one in map summaries."""
        path = path or os.path.join(self.session_dir, "defects.json")
        return load_defects(path) if os.path.isfile(path) else None

    def load(self) -> dict[str, Any]:
        """Load an `exploration_map.json` file from disk."""
        return load_json(self.path)

    def save(self, payload: dict[str, Any]) -> None:
        """Atomically write an `exploration_map.json` v3 payload under the map transaction lock."""
        with locked_file(self.path):
            payload["schema_version"] = MAP_SCHEMA_VERSION
            payload["entry_node_id"] = ENTRY_NODE_ID
            payload["updated_at"] = utc_now_iso()
            save_json(self.path, payload)

    def init(self, *, force: bool = False) -> dict[str, Any]:
        """Initialize `<session_dir>/exploration_map.json` v3 with the permanent virtual `entry` node."""
        with locked_file(self.path):
            now = utc_now_iso()
            payload = self.load() if (os.path.isfile(self.path) and not force) else {"created_at": now, "nodes": [], "edges": []}
            nodes = payload.setdefault("nodes", [])
            if not any(isinstance(node, dict) and node.get("id") == ENTRY_NODE_ID for node in nodes):
                nodes.insert(0, {"id": ENTRY_NODE_ID, "kind": "entry"})
            payload.setdefault("edges", [])
            payload.setdefault("created_at", now)
            self.save(payload)
            return payload

    def upsert_node(
        self, *, node_id: str, screen: str, title: str | None = None,
        environment: dict[str, Any] | None = None, dataset_id: str | None = None,
        entrance_frame: str | None = None,
    ) -> dict[str, Any]:
        """Create or update a state node `(screen, environment, dataset_id)` in `exploration_map.json`."""
        nid = validate_slug(node_id, "node_id")
        if nid == ENTRY_NODE_ID:
            raise ValueError(f"Node id '{ENTRY_NODE_ID}' is reserved for the permanent virtual entry node.")
        clean_screen = self.validate_screen_id(screen, "screen")
        if environment is not None and not isinstance(environment, dict):
            raise ValueError("environment must be a JSON object.")

        with locked_file(self.path):
            data = self.load() if os.path.isfile(self.path) else self.init()
            nodes: list[dict[str, Any]] = data.setdefault("nodes", [{"id": ENTRY_NODE_ID, "kind": "entry"}])
            clean_ds = (str(dataset_id).strip() if dataset_id is not None else "") or None

            entry = next((node for node in nodes if isinstance(node, dict) and node.get("id") == nid), None)
            if entry is None:
                entry = {
                    "id": nid, "kind": "state", "screen": clean_screen,
                    "environment": dict(environment or {}), "dataset_id": clean_ds,
                }
                nodes.append(entry)
            else:
                entry["kind"] = "state"
                entry["screen"] = clean_screen
                entry["environment"] = dict(environment) if environment is not None else (entry.get("environment") or {})
                if dataset_id is not None:
                    entry["dataset_id"] = clean_ds

            if title and title.strip():
                entry["title"] = title.strip()
            if entrance_frame is not None:
                if entrance_frame.strip():
                    entry["entrance_frame"] = entrance_frame.strip()
                else:
                    entry.pop("entrance_frame", None)
            self.save(data)
            return entry

    def delete_node(self, node_id: str) -> dict[str, Any]:
        """Delete an unreferenced state node (virtual `entry` cannot be deleted)."""
        nid = validate_slug(node_id, "node_id")
        if nid == ENTRY_NODE_ID:
            raise ValueError(f"Cannot delete permanent virtual entry node '{ENTRY_NODE_ID}'.")

        with locked_file(self.path):
            data = self.load()
            self.find_node(data, nid)
            for edge in data.get("edges") or []:
                if isinstance(edge, dict) and nid in (edge.get("from"), edge.get("to")):
                    raise ValueError(f"Cannot delete node '{nid}'; still referenced by edge '{edge.get('id')}'.")

            data["nodes"] = [
                node for node in (data.get("nodes") or []) if not (isinstance(node, dict) and node.get("id") == nid)
            ]
            self.save(data)
            return {"deleted_node": nid, "remaining_nodes": len(data["nodes"]) - 1}

    def upsert_edge(
        self, *, edge_id: str, kind: str, from_node: str, to_node: str, action: str | None = None,
        surface: dict[str, str] | None = None, delta: dict[str, Any] | None = None,
        dataset_id: str | None = None, status: str = "pending",
        source_capture: Any = _UNSET, initial_capture: Any = _UNSET, final_capture: Any = _UNSET,
    ) -> dict[str, Any]:
        """Create or update a typed edge in `exploration_map.json` v3."""
        eid = validate_slug(edge_id, "edge_id")
        if kind not in VALID_EDGE_KINDS:
            raise ValueError(f"Invalid edge kind '{kind}'; expected one of {VALID_EDGE_KINDS}")
        if status not in VALID_EDGE_STATUSES:
            raise ValueError(f"Invalid edge status '{status}'; expected one of {VALID_EDGE_STATUSES}")

        u = validate_slug(from_node, "from")
        v = validate_slug(to_node, "to")

        with locked_file(self.path):
            data = self.load()
            node_ids = {str(node.get("id")) for node in (data.get("nodes") or []) if isinstance(node, dict)}
            for role, nid in (("from", u), ("to", v)):
                if nid not in node_ids:
                    raise ValueError(f"Edge '{eid}' references unknown {role} node '{nid}'.")

            errs = _edge_invariant_errors(eid, kind, u, v, delta, dataset_id)
            if errs:
                raise ValueError(errs[0])

            edges: list[dict[str, Any]] = data.setdefault("edges", [])
            entry = next((edge for edge in edges if isinstance(edge, dict) and edge.get("id") == eid), None)
            if entry is None:
                entry = {"id": eid, "behaviors": []}
                edges.append(entry)
            else:
                entry.setdefault("behaviors", [])

            entry.update({"kind": kind, "from": u, "to": v, "status": status})

            for key, raw_value in (("action", action), ("dataset_id", dataset_id)):
                if raw_value is None:
                    continue
                stripped = str(raw_value).strip()
                if stripped:
                    entry[key] = stripped
                else:
                    entry.pop(key, None)

            if surface is not None:
                normalized_surface = self.normalize_surface(surface)
                if normalized_surface is not None:
                    entry["surface"] = normalized_surface
            if delta is not None:
                entry["delta"] = dict(delta)

            captures = (
                ("source_capture", source_capture),
                ("initial_capture", initial_capture),
                ("final_capture", final_capture),
            )
            for key, raw_capture in captures:
                if raw_capture is not _UNSET:
                    entry[key] = CaptureRef.normalize(raw_capture)

            if status == "passed" and "review" in entry:
                self._require_passable_edge(data, eid)
            self.save(data)
            return entry

    def record_edge_capture(
        self, *, edge_id: str, slot: str, capture: str | dict[str, Any], overwrite: bool = False,
    ) -> dict[str, Any]:
        """Attach a capture reference (`source_capture`, `initial_capture`, or `final_capture`) to an edge."""
        if slot not in _CAPTURE_SLOTS:
            raise ValueError(f"Invalid capture slot '{slot}'; expected source_capture, initial_capture, or final_capture.")

        with locked_file(self.path):
            data = self.load()
            edge = self.find_edge(data, edge_id)
            normalized = CaptureRef.normalize(capture)
            if normalized is None:
                raise ValueError("Capture reference cannot be empty.")
            if slot == "initial_capture" and edge.get("initial_capture") and not overwrite:
                raise ValueError(f"Edge '{edge_id}' already has initial_capture; pass --overwrite to replace it.")

            edge[slot] = normalized
            self.save(data)
            return edge

    def _require_passable_edge(self, candidate: dict[str, Any], edge_id: str) -> None:
        diag = self.validate_data(candidate, defects_list=self._load_defects())
        edge_errs = [err for err in diag["errors"] if f"Edge '{edge_id}'" in err]
        if edge_errs:
            raise ValueError("; ".join(edge_errs))

    def set_edge_status(self, edge_id: str, status: str) -> dict[str, Any]:
        """Update an edge's status after verifying preconditions against embedded behaviors and defects."""
        if status not in VALID_EDGE_STATUSES:
            raise ValueError(f"Invalid edge status '{status}'; expected one of {VALID_EDGE_STATUSES}")

        with locked_file(self.path):
            candidate = self.load()
            edge = self.find_edge(candidate, edge_id)
            edge["status"] = status
            if status == "passed":
                self._require_passable_edge(candidate, edge_id)

            self.save(candidate)
            return edge

    def delete_edge(self, edge_id: str, *, prune_orphan_nodes: bool = False) -> dict[str, Any]:
        """Delete an edge while verifying remaining state nodes stay reachable from `entry`."""
        with locked_file(self.path):
            candidate = self.load()
            edges = candidate.get("edges") or []
            match_idx = next(
                (idx for idx, edge in enumerate(edges) if isinstance(edge, dict) and edge.get("id") == edge_id),
                None,
            )
            if match_idx is None:
                raise KeyError(f"Exploration edge not found: {edge_id}")

            del edges[match_idx]
            if prune_orphan_nodes:
                keep = self.reachable_from_entry(candidate)
                candidate["nodes"] = [
                    node for node in (candidate.get("nodes") or [])
                    if isinstance(node, dict) and str(node.get("id")) in keep
                ]

            diag = self.validate_data(candidate)
            if not diag["valid"]:
                raise ValueError(f"Cannot delete edge '{edge_id}': " + "; ".join(diag["errors"]))

            self.save(candidate)
            return {"deleted_edge": edge_id, "remaining_edges": len(edges), "remaining_nodes": len(candidate["nodes"]) - 1}

    def set_review(
        self, *, edge_id: str, goal: str, given: str, when: str, expectation: str,
    ) -> dict[str, Any]:
        """Assign a quality review independently of any source behaviors on the edge."""
        if goal not in REVIEW_GOALS:
            raise ValueError(f"Unknown review goal '{goal}'.")
        fields = {
            "goal": goal, "given": PlainTextValidator.validate(given, "given"),
            "when": PlainTextValidator.validate(when, "when"),
            "expectation": PlainTextValidator.validate(expectation, "expectation"),
        }
        with locked_file(self.path):
            data = self.load()
            edge = self.find_edge(data, edge_id)
            review = edge.setdefault("review", {})
            if any(review.get(k) != v for k, v in fields.items()):
                edge["review"] = {**fields, "checks": [], "revision": review.get("revision", 0) + 1}
                for behavior in edge.get("behaviors", []):
                    _invalidate_behavior_review(behavior)
                    behavior["app_observation"] = None
                edge["status"] = "pending"
                self.save(data)
            return edge["review"]

    @staticmethod
    def review_context(data: dict[str, Any], edge: dict[str, Any]) -> dict[str, Any]:
        """Capture the conditions and requested outcome, excluding votes and internal paths."""
        review = edge.get("review", {})
        return _enrich_behavior(
            {key: review.get(key, "") for key in ("goal", "given", "when", "expectation")}, edge, _node_index(data),
        )

    def upsert_behavior(
        self, *, behavior_id: str, edge_id: str, title: str, given: str, when: str, then_source: str,
        source_frames: list[str] | None = None, motion_summary: str = "", source_fingerprint: str = "",
    ) -> dict[str, Any]:
        """Insert or update an observed BDD behavior directly inside `edge.behaviors[]`."""
        bid = validate_slug(behavior_id, "behavior_id")
        eid = validate_slug(edge_id, "edge_id")

        clean_title = PlainTextValidator.validate(title, "title")
        clean_given = PlainTextValidator.validate(given, "given")
        clean_when = PlainTextValidator.validate(when, "when")
        clean_then = PlainTextValidator.validate(then_source, "then_source")
        clean_motion = PlainTextValidator.validate(motion_summary, "motion_summary", allow_empty=True)

        with locked_file(self.path):
            data = self.load()
            target_edge = self.find_edge(data, eid)
            if target_edge.get("review", {}).get("goal") == "refine":
                raise ValueError("Record refinement requirements with set-review. A comparison needs a build or sync goal.")
            node_map = _node_index(data)
            env_dict, ds_id = _node_context_for_edge(node_map, target_edge)

            raw_frames = source_frames if source_frames else CaptureRef.extract_frames(target_edge.get("source_capture"))
            validated_frames, frame_sha256s = validate_and_hash_frames(
                raw_frames, self.session_dir, field_name="source_frames", require_existing=False,
                empty_error="Behaviors require at least one image in source_frames (or source_capture on the edge).",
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

            now = utc_now_iso()
            try:
                existing_edge, entry = self.find_behavior(data, bid)
            except KeyError:
                existing_edge = entry = None

            moved_from_edge: dict[str, Any] | None = None
            if entry is None:
                if "review" in target_edge:
                    target_edge["review"]["checks"] = []
                entry = {
                    "behavior_id": bid, "app_observation": None, "status": "pending",
                    "behavior_revision": 1,
                    "verdict_note": "", "annotations": [], "judges": [], "created_at": now,
                }
                target_edge.setdefault("behaviors", []).append(entry)
            else:
                prev_src = entry.get("source_evidence") or {}
                prev_fp = str(prev_src.get("fingerprint") or "")
                prev_edge_id = str(existing_edge.get("id") or "") if existing_edge is not None else ""
                prev_env, prev_ds = _node_context_for_edge(node_map, existing_edge) if existing_edge is not None else ({}, None)
                prev_content = (
                    prev_edge_id, prev_env, prev_ds,
                    entry.get("title"), entry.get("given"), entry.get("when"), entry.get("then_source"),
                    prev_src.get("motion_summary"), list(prev_src.get("frame_sha256s") or []),
                )
                new_content = (
                    eid, env_dict, ds_id, clean_title, clean_given, clean_when, clean_then,
                    clean_motion, frame_sha256s,
                )
                if existing_edge is not None and existing_edge is not target_edge:
                    existing_edge["behaviors"] = [
                        b for b in (existing_edge.get("behaviors") or [])
                        if not (isinstance(b, dict) and b.get("behavior_id") == bid)
                    ]
                    target_edge.setdefault("behaviors", []).append(entry)
                    moved_from_edge = existing_edge

                if (prev_fp and prev_fp != computed_fp) or prev_content != new_content:
                    _invalidate_behavior_review(entry)
                    if "review" in target_edge:
                        target_edge["review"]["checks"] = []
                    entry["app_observation"] = None

            entry.update({
                "title": clean_title, "given": clean_given, "when": clean_when,
                "then_source": clean_then, "source_evidence": evidence, "updated_at": now,
            })

            open_defects = _open_defects_by_edge(self._load_defects())
            self._reconcile_edge_status(target_edge, open_defects, promote=False)
            if moved_from_edge is not None:
                self._reconcile_edge_status(moved_from_edge, open_defects, promote=False, behavior_removed=True)

            self.save(data)
            return _enrich_behavior(entry, target_edge, node_map)

    def record_app_observation(
        self, *, behavior_id: str | None = None, edge_id: str | None = None, then_app: str, app_frames: list[str] | None = None,
        observer_id: str = "blind-app-observer",
    ) -> dict[str, Any]:
        """Save a blind description for an edge or a specific source behavior."""
        if bool(behavior_id) == bool(edge_id):
            raise ValueError("Select exactly one of --edge-id and --behavior-id.")
        clean_then_app = PlainTextValidator.validate(then_app, "then_app")
        validated_frames, frame_sha256s = validate_and_hash_frames(
            app_frames, self.session_dir, field_name="app_frames", require_existing=True,
            empty_error="record_app_observation requires at least one verified image in app_frames.",
        )

        with locked_file(self.path):
            data = self.load()
            if behavior_id:
                edge, item = self.find_behavior(data, validate_slug(behavior_id, "behavior_id"))
                if not requires_fidelity(edge):
                    raise ValueError("Use --edge-id for a refinement observation.")
            else:
                edge = self.find_edge(data, str(edge_id))
                if "review" not in edge or requires_fidelity(edge):
                    raise ValueError("Use --edge-id for a destination-only review and --behavior-id for a source behavior.")
                item = edge["review"]
            review = edge.get("review", {})
            token = review.get("capture_token")
            if token and token == review.get("rejected_capture_token"):
                raise ValueError("Prepare a fresh destination capture before recording another observation.")
            node_map = _node_index(data)
            prev_obs = item.get("app_observation")
            observation_changed = (
                not isinstance(prev_obs, dict)
                or str(prev_obs.get("then_app") or "") != clean_then_app
                or list(prev_obs.get("frames") or []) != validated_frames
                or list(prev_obs.get("frame_sha256s") or []) != frame_sha256s
                or prev_obs.get("capture_token") != token
            )
            now = utc_now_iso()
            item["app_observation"] = {
                "then_app": clean_then_app, "frames": validated_frames, "frame_sha256s": frame_sha256s,
                "observer_id": observer_id.strip() or "blind-app-observer", "observed_at": now,
                **({"capture_token": token} if token else {}),
            }
            if observation_changed:
                if behavior_id:
                    _invalidate_behavior_review(item)
                if "review" in edge:
                    review["revision"] = review.get("revision", 0) + 1
                    review["checks"] = []
            item["updated_at"] = now

            open_defects = _open_defects_by_edge(self._load_defects())
            self._reconcile_edge_status(edge, open_defects, promote=False)
            self.save(data)
            return _enrich_behavior(item, edge, node_map)

    def record_quality_decision(
        self, *, edge_id: str, item_id: str, decision: dict[str, Any],
    ) -> None:
        """Commit one reconciled quality check under the same lock as the enclosing edge."""
        with locked_file(self.path):
            data = self.load()
            edge = self.find_edge(data, edge_id)
            check = next(c for c in edge["review"]["checks"] if c["item_id"] == item_id)
            check.update({
                "status": decision["final_status"], "note": decision["note_text"],
                "judges": decision["judges_log"], "annotations": decision["annotations"] or [],
                "review_state": decision["review_state"],
            })
            if decision["clear_app_obs"]:
                self.invalidate_capture(edge)
            self._reconcile_edge_status(edge, _open_defects_by_edge(self._load_defects()), promote=True)
            self.save(data)

    @staticmethod
    def invalidate_capture(edge: dict[str, Any]) -> None:
        """A mismatch invalidates the observation shared by every check on this recording."""
        review = edge.get("review", {})
        review["revision"] = review.get("revision", 0) + 1
        review.pop("app_observation", None)
        if review.get("capture_token"):
            review["rejected_capture_token"] = review["capture_token"]
        for behavior in edge.get("behaviors", []):
            behavior["app_observation"] = None
            behavior["status"] = "pending"
        for check in review.get("checks", []):
            check["status"] = "pending"

    def record_verdict(
        self, *, behavior_id: str, status: str, verdict_note: str = "", judges: list[dict[str, Any]] | None = None,
        annotations: list[dict[str, Any]] | None = None, review_state: dict[str, Any] | None = None,
        clear_app_observation: bool = False, _internal_verified_reconcile: bool = False,
    ) -> dict[str, Any]:
        """Record judge verdict for `behavior_id`, atomically reconciling its enclosing edge status."""
        bid = validate_slug(behavior_id, "behavior_id")
        normalized_status = status.strip().lower()
        if normalized_status not in VALID_BEHAVIOR_STATUSES:
            raise ValueError(f"status '{status}' must be one of {VALID_BEHAVIOR_STATUSES}")
        if normalized_status in ("implemented", "under_review") and not _internal_verified_reconcile:
            raise ValueError(
                f"Direct mutation to status='{normalized_status}' is forbidden; run autorefine.py audit reconcile "
                "after a prepared job, a blind observation of the destination, and two independent judges."
            )

        with locked_file(self.path):
            data = self.load()
            edge, item = self.find_behavior(data, bid)
            node_map = _node_index(data)
            now = utc_now_iso()
            item["status"] = normalized_status
            item["verdict_note"] = verdict_note.strip()
            if clear_app_observation:
                item["app_observation"] = None
                if "review" in edge:
                    self.invalidate_capture(edge)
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
            open_defects = _open_defects_by_edge(self._load_defects())
            self._reconcile_edge_status(edge, open_defects, promote=_internal_verified_reconcile)
            self.save(data)
            return _enrich_behavior(item, edge, node_map)

    @staticmethod
    def summarize_quality(data: dict[str, Any] | None) -> dict[str, Any]:
        """Expose results without publishing private goals, capture paths or internal vote state."""
        items = []
        agreed = judged = 0
        for edge in (data or {}).get("edges", []):
            if "review" not in edge:
                continue
            checks = edge["review"].get("checks") or [{"status": "pending", "check_type": "review"}]
            for check in checks:
                votes = check.get("judges", [])
                if len(votes) >= 2:
                    judged += 1
                    agreed += int(votes[0]["verdict"] == votes[1]["verdict"])
                items.append({
                    "edge_id": edge["id"],
                    **{k: check[k] for k in ("item_id", "check_type", "status", "note", "annotations") if k in check},
                })
        pending = [item for item in items if item["status"] != "PASS"]
        return {
            "total": len(items), "passed": len(items) - len(pending),
            "remaining": len(pending), "items": items, "pending": pending,
            "judge_agreement": {"initial_agreements": agreed, "judged_with_two_judges": judged,
                                "agreement_rate": round(agreed / judged, 4) if judged else None},
        }

    @classmethod
    def summarize_behaviors_data(
        cls, data: dict[str, Any] | None, *, source_label: str = "exploration_map.json",
    ) -> dict[str, Any] | None:
        """Summarize embedded edge behaviors from an in-memory `exploration_map.json` v3 payload."""
        if data is None:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("edges"), list):
            raise ValueError(f"Malformed exploration_map.json at {source_label}: 'edges' must be a list.")

        raw_list = cls.iter_behaviors(data)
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

        unrecorded = [
            edge["id"] for edge in data["edges"]
            if isinstance(edge, dict) and requires_fidelity(edge) and not edge.get("behaviors")
        ]
        total = len(raw_list)
        agreement_rate = round(initial_agreements / judged_pairs, 4) if judged_pairs > 0 else None
        return {
            "schema_version": int(data.get("schema_version") or MAP_SCHEMA_VERSION),
            "total": total, "by_status": counts, "implemented_count": counts["implemented"],
            "remaining_count": total - counts["implemented"],
            "all_implemented": total > 0 and counts["implemented"] == total and not unrecorded,
            "unrecorded_source_edges": unrecorded,
            "missing_behaviors": missing_list,
            "judge_agreement": {
                "judged_with_two_judges": judged_pairs,
                "initial_agreements": initial_agreements,
                "agreement_rate": agreement_rate,
            },
        }

    def summarize_behaviors(self) -> dict[str, Any] | None:
        """Summarize embedded behavior implementation progress and two-judge agreement rate."""
        if not os.path.isfile(self.path):
            return None
        return self.summarize_behaviors_data(self.load(), source_label=self.path)

    def validate(self, *, defects_path: str | None = None) -> dict[str, Any]:
        """Load and validate an `exploration_map.json` v3 file alongside sibling `defects.json`."""
        defects = self._load_defects(defects_path)
        return self.validate_data(self.load(), defects_list=defects)

    def summarize(self) -> dict[str, Any]:
        """Compute node, screen, edge, behavior, and defect coverage summary for `exploration_map.json` v3."""
        data = self.load()
        defects = self._load_defects()
        diag = self.validate_data(data, defects_list=defects)
        nodes = [n for n in (data.get("nodes") or []) if isinstance(n, dict) and n.get("id") != ENTRY_NODE_ID]
        edges = [e for e in (data.get("edges") or []) if isinstance(e, dict)]
        screens = sorted({str(n.get("screen") or "") for n in nodes if n.get("screen")})

        edges_by_status = {status: 0 for status in VALID_EDGE_STATUSES}
        edges_by_kind = {kind: 0 for kind in VALID_EDGE_KINDS}
        for edge in edges:
            status = str(edge.get("status") or "pending")
            kind = str(edge.get("kind") or "ui_action")
            edges_by_status[status] = edges_by_status.get(status, 0) + 1
            edges_by_kind[kind] = edges_by_kind.get(kind, 0) + 1

        next_pending_edge = next(
            (str(e.get("id") or "") for e in edges if str(e.get("status") or "pending") in ("pending", "in_progress")),
            None,
        )

        beh_summary = self.summarize_behaviors_data(data, source_label=self.path)
        out: dict[str, Any] = {
            "schema_version": data.get("schema_version"), "entry_node_id": ENTRY_NODE_ID,
            "valid": diag["valid"], "validation_errors": diag["errors"], "unreachable_nodes": diag["unreachable_nodes"],
            "node_count": len(nodes), "screen_count": len(screens), "screens": screens, "edge_count": len(edges),
            "edges_by_status": edges_by_status, "edges_by_kind": edges_by_kind, "next_pending_edge": next_pending_edge,
            "behaviors": beh_summary, "quality": self.summarize_quality(data),
        }
        if defects is not None:
            defect_summary = summarize_defects_data(defects)
            out["defect_count"] = defect_summary["total"]
            out["defects_by_status"] = defect_summary["by_status"]
            out["defects_by_category"] = defect_summary["by_category"]
        return out


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

extract_capture_frames = CaptureRef.extract_frames
extract_capture_settled_frame = CaptureRef.extract_settled_frame
summarize_behaviors_data = ExplorationMap.summarize_behaviors_data


def load_map(path: str) -> dict[str, Any]:
    return ExplorationMap(path).load()


def save_map(path: str, payload: dict[str, Any]) -> None:
    ExplorationMap(path).save(payload)


def init_exploration_map(map_path: str, *, force: bool = False) -> dict[str, Any]:
    return ExplorationMap(map_path).init(force=force)


def upsert_node(
    map_path: str, *, node_id: str, screen: str, title: str | None = None,
    environment: dict[str, Any] | None = None, dataset_id: str | None = None,
    entrance_frame: str | None = None,
) -> dict[str, Any]:
    return ExplorationMap(map_path).upsert_node(
        node_id=node_id, screen=screen, title=title, environment=environment, dataset_id=dataset_id,
        entrance_frame=entrance_frame,
    )


def delete_node(map_path: str, node_id: str) -> dict[str, Any]:
    return ExplorationMap(map_path).delete_node(node_id)


def upsert_edge(
    map_path: str, *, edge_id: str, kind: str, from_node: str, to_node: str, action: str | None = None,
    surface: dict[str, str] | None = None, delta: dict[str, Any] | None = None,
    dataset_id: str | None = None, status: str = "pending",
    source_capture: Any = _UNSET, initial_capture: Any = _UNSET, final_capture: Any = _UNSET,
) -> dict[str, Any]:
    return ExplorationMap(map_path).upsert_edge(
        edge_id=edge_id, kind=kind, from_node=from_node, to_node=to_node, action=action, surface=surface,
        delta=delta, dataset_id=dataset_id, status=status,
        source_capture=source_capture, initial_capture=initial_capture, final_capture=final_capture,
    )


def record_edge_capture(
    map_path: str, *, edge_id: str, slot: str, capture: str | dict[str, Any], overwrite: bool = False,
) -> dict[str, Any]:
    return ExplorationMap(map_path).record_edge_capture(
        edge_id=edge_id, slot=slot, capture=capture, overwrite=overwrite,
    )


def set_edge_status(map_path: str, edge_id: str, status: str) -> dict[str, Any]:
    return ExplorationMap(map_path).set_edge_status(edge_id, status)


def delete_edge(map_path: str, edge_id: str, *, prune_orphan_nodes: bool = False) -> dict[str, Any]:
    return ExplorationMap(map_path).delete_edge(edge_id, prune_orphan_nodes=prune_orphan_nodes)


def upsert_behavior(
    map_path: str, *, behavior_id: str, edge_id: str, title: str, given: str, when: str, then_source: str,
    source_frames: list[str] | None = None, motion_summary: str = "", source_fingerprint: str = "",
) -> dict[str, Any]:
    return ExplorationMap(map_path).upsert_behavior(
        behavior_id=behavior_id, edge_id=edge_id, title=title, given=given, when=when, then_source=then_source,
        source_frames=source_frames, motion_summary=motion_summary, source_fingerprint=source_fingerprint,
    )


def record_app_observation(
    map_path: str, *, behavior_id: str | None = None, edge_id: str | None = None, then_app: str, app_frames: list[str] | None = None,
    observer_id: str = "blind-app-observer",
) -> dict[str, Any]:
    return ExplorationMap(map_path).record_app_observation(
        behavior_id=behavior_id, edge_id=edge_id, then_app=then_app, app_frames=app_frames, observer_id=observer_id,
    )


def record_behavior_verdict(
    map_path: str, *, behavior_id: str, status: str, verdict_note: str = "",
    judges: list[dict[str, Any]] | None = None, annotations: list[dict[str, Any]] | None = None,
    review_state: dict[str, Any] | None = None, clear_app_observation: bool = False,
    _internal_verified_reconcile: bool = False,
) -> dict[str, Any]:
    return ExplorationMap(map_path).record_verdict(
        behavior_id=behavior_id, status=status, verdict_note=verdict_note, judges=judges,
        annotations=annotations, review_state=review_state, clear_app_observation=clear_app_observation,
        _internal_verified_reconcile=_internal_verified_reconcile,
    )


def summarize_behaviors(map_path: str) -> dict[str, Any] | None:
    return ExplorationMap(map_path).summarize_behaviors()


def validate_map(map_path: str, *, defects_path: str | None = None) -> dict[str, Any]:
    return ExplorationMap(map_path).validate(defects_path=defects_path)


def summarize_map(map_path: str) -> dict[str, Any]:
    return ExplorationMap(map_path).summarize()


# ---------------------------------------------------------------------------
# CLI subcommand handler (`autorefine.py exploration-map ...`)
# ---------------------------------------------------------------------------


def _resolve_map_path(args: argparse.Namespace) -> str:
    if getattr(args, "map", None):
        return os.path.abspath(args.map)
    return os.path.abspath(os.path.join(args.session_dir, "exploration_map.json"))


def _add_map_location_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument("--session-dir", default=".", help="Locate exploration_map.json here (default: current directory).")
    subparser.add_argument("--map", default=None, help="Explicit path to exploration_map.json (overrides --session-dir).")


def _parse_capture_arg(raw_path: str | None, raw_json: str | None, *, default: Any = None) -> Any:
    if raw_json is not None:
        return parse_json_argument(raw_json, "--capture-json", dict)
    if raw_path is not None:
        return raw_path.strip() or None
    return default


def build_exploration_map_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autorefine.py exploration-map",
        description="Manage single-root exploration state graphs and embedded edge behaviors (exploration_map.json v3)."
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    parser.epilog = (
        "Use lowercase IDs with letters, digits, underscores or hyphens. Start with a letter or digit. "
        "Use COMMAND --help for examples. Invalid inputs exit 2."
    )

    p_init = add_command(
        sub, "init", "Initialize a version 3 map with the permanent entry node.",
        "Print the map as JSON. Preserve existing nodes and edges unless explicitly reset.",
        example='--session-dir "$session_dir"',
    )
    _add_map_location_args(p_init)
    p_init.add_argument("--force", action="store_true", help="Discard the existing graph, captures and embedded behaviors.")

    p_node = add_command(
        sub, "upsert-node", "Save a screen, environment and dataset as a state node.",
        "Print the node as JSON. Use separate nodes for distinct states of the same screen.",
        example='--session-dir "$session_dir" --node-id s0 --screen inbox --environment-json \'{"appearance":"light"}\' --dataset-id standard',
    )
    _add_map_location_args(p_node)
    p_node.add_argument("--node-id", required=True, help="Identify the state by a lowercase slug. The ID entry is reserved.")
    p_node.add_argument("--screen", required=True, help="Name the logical screen with a slug matching ^[a-z][a-z0-9_-]*$.")
    p_node.add_argument("--title", default=None, help="Give the state a readable display title.")
    p_node.add_argument("--entrance-frame", help="Use this destination screenshot for the scene in the report. Pass an empty string to clear it.")
    p_node.add_argument("--environment-json", default=None, help="Supply a JSON object or file describing conditions such as size and appearance.")
    p_node.add_argument("--dataset-id", default=None, help="Identify the loaded data preset. Pass an empty string to clear it.")

    p_del_node = add_command(
        sub, "delete-node", "Remove an unreferenced state and print the remaining count as JSON.",
        "Deleting entry or a node linked by an edge exits 2.", example='--session-dir "$session_dir" --node-id unused',
    )
    _add_map_location_args(p_del_node)
    p_del_node.add_argument("--node-id", required=True, help="Select the state to remove.")

    p_edge = add_command(
        sub, "upsert-edge", "Link two existing nodes and print the saved transition as JSON.",
        "A launch connects entry to a state. Other transitions connect states. Supply JSON objects "
        "inline or by filename. Omitted captures are preserved. An empty capture object clears its slot.",
        example='--session-dir "$session_dir" --edge-id e0 --kind launch --from-node entry --to-node s0',
    )
    _add_map_location_args(p_edge)
    p_edge.add_argument("--edge-id", required=True, help="Assign a stable lowercase slug to the transition.")
    p_edge.add_argument("--kind", required=True, choices=list(VALID_EDGE_KINDS), help="Select the trigger for the transition.")
    p_edge.add_argument("--from-node", required=True, help="Use entry for launch or an existing state ID for other triggers.")
    p_edge.add_argument("--to-node", required=True, help="Select the resulting state ID.")
    p_edge.add_argument("--action", default=None, help="Describe the interaction for a ui_action edge.")
    p_edge.add_argument("--surface-json", default=None, help='Identify the interaction with a kind and target, e.g. {"kind":"keyboard","target":"Return"}.')
    p_edge.add_argument("--delta-json", default=None, help='Supply a nonempty change object for environment_change, e.g. {"appearance":"dark"}.')
    p_edge.add_argument("--dataset-id", default=None, help="Supply the new dataset ID for dataset_change.")
    p_edge.add_argument("--status", default="pending", choices=list(VALID_EDGE_STATUSES),
                        help="Set progress (default: %(default)s, including on update). Use set-edge-status to verify a pass.")
    for slot, label in (("source", "source"), ("initial", "initial destination"), ("final", "verified destination")):
        p_edge.add_argument(f"--{slot}-capture", default=None, help=f"Set the {label} image path.")
        p_edge.add_argument(f"--{slot}-capture-json", default=None, help=f"Set the {label} capture with frames and optional settled_frame.")

    p_del_edge = add_command(
        sub, "delete-edge", "Remove an edge and its embedded behaviors.",
        "Print remaining counts as JSON. An invalid or disconnected result exits 2 without saving.",
        example='--session-dir "$session_dir" --edge-id unused',
    )
    _add_map_location_args(p_del_edge)
    p_del_edge.add_argument("--edge-id", required=True, help="Select the transition to remove.")
    p_del_edge.add_argument("--prune-orphan-nodes", action="store_true", help="Also drop states that become unreachable from entry.")

    p_cap = add_command(
        sub, "record-capture", "Attach evidence to an existing edge and print the updated edge as JSON.",
        "Supply --capture or --capture-json. Use session-relative paths. A span may also include "
        "run_dir, case_id, video, clip_start_sec, clip_end_sec and note.",
        example='--session-dir "$session_dir" --edge-id e0 --slot initial_capture '
                '--capture-json \'{"run_dir":"run-1","frames":["run-1/inbox.png"]}\'',
    )
    _add_map_location_args(p_cap)
    p_cap.add_argument("--edge-id", required=True, help="Identify the captured transition.")
    p_cap.add_argument("--slot", required=True, choices=list(_CAPTURE_SLOTS),
                       help="Select the source capture, initial destination capture or verified destination capture.")
    p_cap.add_argument("--capture", default=None, help="Provide a single image path.")
    p_cap.add_argument("--capture-json", default=None,
                       help="Supply an inline object or JSON file with ordered frames. By default the last frame is the settled_frame.")
    p_cap.add_argument("--overwrite", action="store_true", help="Allow replacing the protected initial_capture. Other slots can always be updated.")

    p_st = add_command(
        sub, "set-edge-status", "Change progress and print the updated edge as JSON.",
        "Marking an edge passed exits 2 if any attached behavior is unimplemented or any open defect references it.",
        example='--session-dir "$session_dir" --edge-id e0 --status passed',
    )
    _add_map_location_args(p_st)
    p_st.add_argument("--edge-id", required=True, help="Select an existing transition.")
    p_st.add_argument("--status", required=True, choices=list(VALID_EDGE_STATUSES), help="Set the new exploration status.")

    p_review = add_command(
        sub, "set-review", "Set the destination quality requirements for one interaction.",
        "Write a neutral trigger and the requested visible result. Add source behaviors with upsert-behavior "
        "only when the request requires a comparison.",
        example='--session-dir "$session_dir" --edge-id open --goal refine --given "The device list is visible." '
                '--when "Select a device." --expectation "Show its full name and role in a smoothly sliding panel."',
    )
    _add_map_location_args(p_review)
    p_review.add_argument("--edge-id", required=True, help="Select a transition to review.")
    p_review.add_argument("--goal", required=True, choices=REVIEW_GOALS,
                          help="Use build or sync to require source fidelity, or refine for destination quality alone.")
    p_review.add_argument("--given", required=True, help="Describe the initial conditions without expectations.")
    p_review.add_argument("--when", required=True, help="Describe the user action or external trigger.")
    p_review.add_argument("--expectation", required=True, help="Give the judge the required outcome and intentional design context.")

    p_beh = add_command(
        sub, "upsert-behavior", "Save a behavior observed in the source on an edge and print it as JSON.",
        "Describe what a person sees in plain language. Include at least one source image directly "
        "or via source_capture. Changing evidence can reopen the behavior for review.",
        example='--session-dir "$session_dir" --edge-id e0 --behavior-id inbox_visible --title "Inbox opens" '
                '--given "I have messages." --when "I launch the app." --then-source "The inbox shows my messages." '
                '--source-frames source/captures/inbox.png',
    )
    _add_map_location_args(p_beh)
    p_beh.add_argument("--behavior-id", required=True, help="Use a lowercase slug unique across the map. Reuse it to edit or move the behavior.")
    p_beh.add_argument("--edge-id", required=True, help="Select the transition that owns this behavior.")
    p_beh.add_argument("--title", required=True, help="Name one observable behavior.")
    p_beh.add_argument("--given", required=True, help="Describe the initial conditions.")
    p_beh.add_argument("--when", required=True, help="Describe the user action or external trigger.")
    p_beh.add_argument("--then-source", required=True, help="Describe the visible result in the source.")
    p_beh.add_argument("--source-frames", default=None, help="List source images separated by commas. Defaults to the edge's source_capture.")
    p_beh.add_argument("--motion-summary", default="", help="Describe the visible movement and its timing.")
    p_beh.add_argument("--source-fingerprint", default="", help="Override the fingerprint normally computed from context, behavior and images.")

    p_obs = add_command(
        sub, "record-app-observation", "Save a blind observation of the destination and print the updated behavior as JSON.",
        "Changed text or frame content resets the prior review. Prepare fresh judge prompts before comparison.",
        example='--session-dir "$session_dir" --behavior-id inbox_visible --then-app "Messages fill the inbox." '
                '--app-frames run-1/inbox.png',
    )
    _add_map_location_args(p_obs)
    target = p_obs.add_mutually_exclusive_group(required=True)
    target.add_argument("--edge-id", help="Select an edge with only destination quality requirements.")
    target.add_argument("--behavior-id", help="Select the behavior corresponding to the observer's task.")
    p_obs.add_argument("--then-app", required=True, help="Record what the observer saw in the destination.")
    p_obs.add_argument("--app-frames", required=True, help="List the inspected destination frames in order, separated by commas.")
    p_obs.add_argument("--observer-id", default="blind-app-observer", help="Identify the observer (default: %(default)s).")

    p_ver = add_command(
        sub, "record-verdict", "Record an incomplete behavior status and print the updated behavior as JSON.",
        "Only audit reconcile can mark a behavior implemented or under_review.",
        example='--session-dir "$session_dir" --behavior-id inbox_visible --status pending --note "Awaiting new frames."',
    )
    _add_map_location_args(p_ver)
    p_ver.add_argument("--behavior-id", required=True, help="Select the behavior to update.")
    p_ver.add_argument("--status", choices=list(CLI_MUTABLE_BEHAVIOR_STATUSES), required=True, help="Set the outstanding review status.")
    p_ver.add_argument("--note", default="", help="Explain the evidence or remaining uncertainty.")
    p_ver.add_argument("--judges-json", default=None, help="Pass an inline JSON array of objects with judge_id, verdict and note.")

    p_val = add_command(
        sub, "validate", "Check reachability from entry, behavior consistency and open defects.",
        "Print JSON diagnostics. Exit 0 means valid. Exit 2 indicates errors to fix before publishing.",
        example='--session-dir "$session_dir"',
    )
    _add_map_location_args(p_val)

    p_sum = add_command(
        sub, "summary", "Print JSON coverage for states, transitions, behaviors and defects.",
        example='--session-dir "$session_dir"',
    )
    _add_map_location_args(p_sum)
    return parser


def cli_main(argv: list[str] | None = None) -> int:
    args = build_exploration_map_parser().parse_args(argv)
    map_path = _resolve_map_path(args)
    try:
        if args.command == "init":
            out = init_exploration_map(map_path, force=args.force)
        elif args.command == "upsert-node":
            out = upsert_node(
                map_path,
                node_id=args.node_id,
                screen=args.screen,
                title=args.title,
                entrance_frame=args.entrance_frame,
                environment=parse_json_argument(args.environment_json, "--environment-json", dict),
                dataset_id=args.dataset_id,
            )
        elif args.command == "delete-node":
            out = delete_node(map_path, args.node_id)
        elif args.command == "upsert-edge":
            out = upsert_edge(
                map_path,
                edge_id=args.edge_id,
                kind=args.kind,
                from_node=args.from_node,
                to_node=args.to_node,
                action=args.action,
                surface=parse_json_argument(args.surface_json, "--surface-json", dict),
                delta=parse_json_argument(args.delta_json, "--delta-json", dict),
                dataset_id=args.dataset_id,
                status=args.status,
                source_capture=_parse_capture_arg(args.source_capture, args.source_capture_json, default=_UNSET),
                initial_capture=_parse_capture_arg(args.initial_capture, args.initial_capture_json, default=_UNSET),
                final_capture=_parse_capture_arg(args.final_capture, args.final_capture_json, default=_UNSET),
            )
        elif args.command == "delete-edge":
            out = delete_edge(map_path, args.edge_id, prune_orphan_nodes=args.prune_orphan_nodes)
        elif args.command == "record-capture":
            cap = _parse_capture_arg(args.capture, args.capture_json)
            if cap is None:
                raise ValueError("record-capture requires --capture or --capture-json.")
            out = record_edge_capture(map_path, edge_id=args.edge_id, slot=args.slot, capture=cap, overwrite=args.overwrite)
        elif args.command == "set-edge-status":
            out = set_edge_status(map_path, args.edge_id, args.status)
        elif args.command == "set-review":
            out = ExplorationMap(map_path).set_review(
                edge_id=args.edge_id, goal=args.goal, given=args.given, when=args.when, expectation=args.expectation,
            )
        elif args.command == "upsert-behavior":
            out = upsert_behavior(
                map_path,
                behavior_id=args.behavior_id,
                edge_id=args.edge_id,
                title=args.title,
                given=args.given,
                when=args.when,
                then_source=args.then_source,
                source_frames=split_optional_csv(args.source_frames),
                motion_summary=args.motion_summary,
                source_fingerprint=args.source_fingerprint,
            )
        elif args.command == "record-app-observation":
            out = record_app_observation(
                map_path,
                behavior_id=args.behavior_id,
                edge_id=args.edge_id, then_app=args.then_app,
                app_frames=split_optional_csv(args.app_frames),
                observer_id=args.observer_id,
            )
        elif args.command == "record-verdict":
            judges = json.loads(args.judges_json) if args.judges_json else None
            out = record_behavior_verdict(
                map_path,
                behavior_id=args.behavior_id,
                status=args.status,
                verdict_note=args.note,
                judges=judges,
                _internal_verified_reconcile=False,
            )
        elif args.command == "validate":
            diag = validate_map(map_path)
            print(json.dumps(diag, indent=2))
            return 0 if diag["valid"] else 2
        elif args.command == "summary":
            out = summarize_map(map_path)
        else:
            return 1
        print(json.dumps(out, indent=2))
        return 0
    except (ValueError, KeyError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
