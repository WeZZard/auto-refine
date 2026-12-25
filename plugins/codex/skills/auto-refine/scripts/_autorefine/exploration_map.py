"""Exploration state graph v2 schema, mutations, validation, and summary (Layer 2)."""

from __future__ import annotations

import json
import os
import re
from collections import deque
from typing import Any

from _autorefine.primitives import load_json, locked_file, save_json, utc_now_iso, validate_slug
from _autorefine.ledgers import load_defects, summarize_defects

MAP_SCHEMA_VERSION = 2
ENTRY_NODE_ID = "entry"
VALID_NODE_KINDS = ("entry", "state")
VALID_EDGE_KINDS = ("launch", "ui_action", "environment_change", "dataset_change")
VALID_EDGE_STATUSES = ("pending", "in_progress", "passed", "deferred", "skipped")
VALID_SURFACE_KINDS = ("accessibility", "responder_chain", "keyboard", "menu", "gesture", "dom", "runtime")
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


def _load_session_ledgers(
    map_path: str, behaviors_path: str | None = None, defects_path: str | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    session_dir = os.path.dirname(os.path.abspath(map_path))
    resolved_beh_path = behaviors_path or os.path.join(session_dir, "behaviors.json")
    resolved_def_path = defects_path or os.path.join(session_dir, "defects.json")

    beh_idx: dict[str, dict[str, Any]] = {}
    if os.path.isfile(resolved_beh_path):
        for behavior in load_json(resolved_beh_path).get("behaviors") or []:
            if isinstance(behavior, dict) and behavior.get("behavior_id"):
                beh_idx[str(behavior["behavior_id"])] = behavior

    defects = load_defects(resolved_def_path) if os.path.isfile(resolved_def_path) else []
    return beh_idx, defects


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
    """Manages `exploration_map.json` v2 schema mutations, graph reachability, and coverage summaries."""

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
    def clean_behavior_ids(cls, raw_ids: list[str] | None) -> list[str]:
        """Validate and deduplicate behavior IDs attached to an edge."""
        out: list[str] = []
        for raw in raw_ids or []:
            text = str(raw or "").strip()
            if not text:
                continue
            bid = validate_slug(text, "behavior_ids")
            if bid not in out:
                out.append(bid)
        return out

    @classmethod
    def find_node(cls, data: dict[str, Any], node_id: str) -> dict[str, Any]:
        """Locate a node by `id` or raise KeyError."""
        return _find_by_id(data.get("nodes"), node_id, "node")

    @classmethod
    def find_edge(cls, data: dict[str, Any], edge_id: str) -> dict[str, Any]:
        """Locate an edge by `id` or raise KeyError."""
        return _find_by_id(data.get("edges"), edge_id, "edge")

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
    def _validate_nodes(
        cls, nodes_raw: Any, errors: list[str],
    ) -> tuple[list[str], dict[str, dict[str, Any]], set[str], bool]:
        if not isinstance(nodes_raw, list):
            errors.append("'nodes' must be a list.")
            return [], {}, set(), False

        node_ids: list[str] = []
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
                for forbidden in ("screen", "environment", "dataset_id"):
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
                if node.get("dataset_id") is not None and not isinstance(node.get("dataset_id"), str):
                    errors.append(f"Node '{nid}': 'dataset_id' must be a string or null.")

            node_ids.append(nid)
            node_map[nid] = node

        if not has_entry:
            errors.append(f"Missing permanent virtual entry node {{'id': '{ENTRY_NODE_ID}', 'kind': 'entry'}}.")
        return node_ids, node_map, screens, has_entry

    @classmethod
    def _validate_edges(
        cls, edges_raw: Any, node_map: dict[str, dict[str, Any]],
        behaviors_index: dict[str, dict[str, Any]] | None,
        defects_list: list[dict[str, Any]] | None, errors: list[str],
    ) -> set[str]:
        if not isinstance(edges_raw, list):
            errors.append("'edges' must be a list.")
            return set()

        open_defects_by_edge: dict[str, list[str]] = {}
        for defect in defects_list or []:
            if isinstance(defect, dict) and str(defect.get("status") or "open").lower() == "open":
                defect_id = str(defect.get("defect_id") or "<unknown>")
                for eid in defect.get("edge_ids") or []:
                    open_defects_by_edge.setdefault(str(eid), []).append(defect_id)

        edge_ids: set[str] = set()
        beh_idx = behaviors_index or {}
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

            if status == "passed":
                if eid in open_defects_by_edge:
                    errors.append(
                        f"Edge '{eid}' cannot have status='passed' while open defects reference it: "
                        f"{open_defects_by_edge[eid]}."
                    )
                for bid in edge.get("behavior_ids") or []:
                    behavior_obj = beh_idx.get(str(bid))
                    if behavior_obj is not None and str(behavior_obj.get("status") or "pending") != "implemented":
                        errors.append(
                            f"Edge '{eid}' cannot have status='passed' while behavior '{bid}' "
                            f"has status='{behavior_obj.get('status')}'."
                        )
        return edge_ids

    @classmethod
    def validate_data(
        cls, data: dict[str, Any], *, behaviors_index: dict[str, dict[str, Any]] | None = None,
        defects_list: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Validate `exploration_map.json` v2 invariants and single-root reachability from `entry`."""
        errors: list[str] = []
        version = data.get("schema_version")
        if version != MAP_SCHEMA_VERSION:
            errors.append(f"Expected schema_version={MAP_SCHEMA_VERSION}, got {version!r}.")
        entry_id = str(data.get("entry_node_id") or "").strip()
        if entry_id != ENTRY_NODE_ID:
            errors.append(f"Expected entry_node_id={ENTRY_NODE_ID!r}, got {entry_id!r}.")

        node_ids, node_map, screens, has_entry = cls._validate_nodes(data.get("nodes"), errors)
        edge_ids = cls._validate_edges(data.get("edges"), node_map, behaviors_index, defects_list, errors)

        reachable = cls.reachable_from_entry(data) if has_entry else set()
        state_node_ids = [nid for nid in node_ids if nid != ENTRY_NODE_ID]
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

    def load(self) -> dict[str, Any]:
        """Load an `exploration_map.json` file from disk."""
        return load_json(self.path)

    def save(self, payload: dict[str, Any]) -> None:
        """Atomically write an `exploration_map.json` v2 payload under the map transaction lock."""
        with locked_file(self.path):
            payload["schema_version"] = MAP_SCHEMA_VERSION
            payload["entry_node_id"] = ENTRY_NODE_ID
            payload["updated_at"] = utc_now_iso()
            save_json(self.path, payload)

    def init(self, *, force: bool = False) -> dict[str, Any]:
        """Initialize `<session_dir>/exploration_map.json` v2 with the permanent virtual `entry` node."""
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
        dataset_id: str | None = None, behavior_ids: list[str] | None = None, status: str = "pending",
        source_capture: Any = _UNSET, initial_capture: Any = _UNSET, final_capture: Any = _UNSET,
    ) -> dict[str, Any]:
        """Create or update a typed edge in `exploration_map.json` v2."""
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
                entry = {"id": eid, "behavior_ids": []}
                edges.append(entry)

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
            if behavior_ids is not None:
                entry["behavior_ids"] = self.clean_behavior_ids(behavior_ids)

            captures = (
                ("source_capture", source_capture),
                ("initial_capture", initial_capture),
                ("final_capture", final_capture),
            )
            for key, raw_capture in captures:
                if raw_capture is not _UNSET:
                    entry[key] = CaptureRef.normalize(raw_capture)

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

    def set_edge_status(self, edge_id: str, status: str) -> dict[str, Any]:
        """Update an edge's status after verifying preconditions against sibling behaviors and defects."""
        if status not in VALID_EDGE_STATUSES:
            raise ValueError(f"Invalid edge status '{status}'; expected one of {VALID_EDGE_STATUSES}")

        with locked_file(self.path):
            candidate = json.loads(json.dumps(self.load()))
            edge = self.find_edge(candidate, edge_id)
            edge["status"] = status
            if status == "passed":
                beh_idx, defects = _load_session_ledgers(self.path)
                diag = self.validate_data(candidate, behaviors_index=beh_idx, defects_list=defects)
                edge_errs = [err for err in diag["errors"] if f"Edge '{edge_id}'" in err]
                if edge_errs:
                    raise ValueError("; ".join(edge_errs))

            self.save(candidate)
            return edge

    def delete_edge(self, edge_id: str, *, prune_orphan_nodes: bool = False) -> dict[str, Any]:
        """Delete an edge while verifying remaining state nodes stay reachable from `entry`."""
        with locked_file(self.path):
            candidate = json.loads(json.dumps(self.load()))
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

    def sync_edge_status_from_behaviors(self, behaviors_path: str, edge_id: str) -> dict[str, Any] | None:
        """Refresh an edge's status from all behaviors linked to `edge_id` without overriding open defects."""
        if not os.path.isfile(self.path) or not os.path.isfile(behaviors_path):
            return None

        with locked_file(self.path):
            data = self.load()
            edge = next((e for e in (data.get("edges") or []) if isinstance(e, dict) and e.get("id") == edge_id), None)
            if edge is None:
                return None

            linked_behaviors = [
                b for b in (load_json(behaviors_path).get("behaviors") or [])
                if isinstance(b, dict) and str(b.get("edge_id") or "") == edge_id
            ]
            if not linked_behaviors:
                return edge

            merged_ids = [
                *(edge.get("behavior_ids") or []),
                *(str(b["behavior_id"]) for b in linked_behaviors if b.get("behavior_id")),
            ]
            edge["behavior_ids"] = list(dict.fromkeys(merged_ids))

            statuses = {str(b.get("status") or "pending").lower() for b in linked_behaviors}
            _, defects = _load_session_ledgers(self.path, behaviors_path=behaviors_path)
            has_open_defect = any(
                str(d.get("status") or "open").lower() == "open" and edge_id in (d.get("edge_ids") or [])
                for d in defects
            )

            if statuses == {"implemented"} and not has_open_defect:
                edge["status"] = "passed"
            elif statuses & {"missing", "unresolved", "under_review"}:
                edge["status"] = "in_progress"
            else:
                edge["status"] = "pending"

            self.save(data)
            return edge

    def validate(self, *, behaviors_path: str | None = None, defects_path: str | None = None) -> dict[str, Any]:
        """Load and validate an `exploration_map.json` v2 file alongside sibling `behaviors.json` / `defects.json`."""
        beh_idx, defects = _load_session_ledgers(self.path, behaviors_path=behaviors_path, defects_path=defects_path)
        return self.validate_data(self.load(), behaviors_index=beh_idx, defects_list=defects)

    def summarize(self) -> dict[str, Any]:
        """Compute node, screen, edge, and defect coverage summary for `exploration_map.json` v2."""
        data = self.load()
        diag = self.validate()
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

        out: dict[str, Any] = {
            "schema_version": data.get("schema_version"), "entry_node_id": ENTRY_NODE_ID,
            "valid": diag["valid"], "validation_errors": diag["errors"], "unreachable_nodes": diag["unreachable_nodes"],
            "node_count": len(nodes), "screen_count": len(screens), "screens": screens, "edge_count": len(edges),
            "edges_by_status": edges_by_status, "edges_by_kind": edges_by_kind, "next_pending_edge": next_pending_edge,
        }
        defects_path = os.path.join(self.session_dir, "defects.json")
        if os.path.isfile(defects_path):
            defect_summary = summarize_defects(defects_path)
            out["defect_count"] = defect_summary["total"]
            out["defects_by_status"] = defect_summary["by_status"]
            out["defects_by_category"] = defect_summary["by_category"]
        return out


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

normalize_capture_ref = CaptureRef.normalize
extract_capture_frames = CaptureRef.extract_frames
extract_capture_settled_frame = CaptureRef.extract_settled_frame
validate_screen_id = ExplorationMap.validate_screen_id
find_node = ExplorationMap.find_node
find_edge = ExplorationMap.find_edge
normalize_surface = ExplorationMap.normalize_surface
clean_behavior_id_list = ExplorationMap.clean_behavior_ids
reachable_from_entry = ExplorationMap.reachable_from_entry
validate_map_data = ExplorationMap.validate_data


def load_map(path: str) -> dict[str, Any]:
    return ExplorationMap(path).load()


def save_map(path: str, payload: dict[str, Any]) -> None:
    ExplorationMap(path).save(payload)


def init_exploration_map(map_path: str, *, force: bool = False) -> dict[str, Any]:
    return ExplorationMap(map_path).init(force=force)


def upsert_node(
    map_path: str, *, node_id: str, screen: str, title: str | None = None,
    environment: dict[str, Any] | None = None, dataset_id: str | None = None,
) -> dict[str, Any]:
    return ExplorationMap(map_path).upsert_node(
        node_id=node_id, screen=screen, title=title, environment=environment, dataset_id=dataset_id,
    )


def delete_node(map_path: str, node_id: str) -> dict[str, Any]:
    return ExplorationMap(map_path).delete_node(node_id)


def upsert_edge(
    map_path: str, *, edge_id: str, kind: str, from_node: str, to_node: str, action: str | None = None,
    surface: dict[str, str] | None = None, delta: dict[str, Any] | None = None,
    dataset_id: str | None = None, behavior_ids: list[str] | None = None, status: str = "pending",
    source_capture: Any = _UNSET, initial_capture: Any = _UNSET, final_capture: Any = _UNSET,
) -> dict[str, Any]:
    return ExplorationMap(map_path).upsert_edge(
        edge_id=edge_id, kind=kind, from_node=from_node, to_node=to_node, action=action, surface=surface,
        delta=delta, dataset_id=dataset_id, behavior_ids=behavior_ids, status=status,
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


def sync_edge_status_from_behaviors(map_path: str, behaviors_path: str, edge_id: str) -> dict[str, Any] | None:
    return ExplorationMap(map_path).sync_edge_status_from_behaviors(behaviors_path, edge_id)


def validate_map(
    map_path: str, *, behaviors_path: str | None = None, defects_path: str | None = None,
) -> dict[str, Any]:
    return ExplorationMap(map_path).validate(behaviors_path=behaviors_path, defects_path=defects_path)


def summarize_map(map_path: str) -> dict[str, Any]:
    return ExplorationMap(map_path).summarize()

# ---------------------------------------------------------------------------
# CLI subcommand handler (`autorefine.py exploration-map ...`)
# ---------------------------------------------------------------------------

import argparse
import json
import os
import sys
from typing import Any



def _parse_json_object(raw: str | None, flag_name: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return {}
    parsed = json.load(open(stripped, "r", encoding="utf-8")) if os.path.isfile(stripped) else json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError(f"{flag_name} must decode to a JSON object.")
    return parsed


def _parse_capture_arg(raw_path: str | None, raw_json: str | None, *, default: Any = None) -> Any:
    if raw_json is not None:
        return _parse_json_object(raw_json, "--capture-json")
    if raw_path is not None:
        return raw_path.strip() or None
    return default


def _split_csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    return [x.strip() for x in raw.split(",") if x.strip()]


def build_exploration_map_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autorefine.py exploration-map",
        description="Manage single-root exploration state graphs (exploration_map.json v2) anchored at virtual 'entry'."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize exploration_map.json v2 with permanent virtual 'entry' node.")
    p_init.add_argument("--map", required=True)
    p_init.add_argument("--force", action="store_true")

    p_node = sub.add_parser("upsert-node", help="Create or update a state node (screen, environment, dataset_id).")
    p_node.add_argument("--map", required=True)
    p_node.add_argument("--node-id", required=True)
    p_node.add_argument("--screen", required=True)
    p_node.add_argument("--title", default=None)
    p_node.add_argument("--environment-json", default=None)
    p_node.add_argument("--dataset-id", default=None)

    p_del_node = sub.add_parser("delete-node", help="Delete an unreferenced state node.")
    p_del_node.add_argument("--map", required=True)
    p_del_node.add_argument("--node-id", required=True)

    p_edge = sub.add_parser("upsert-edge", help="Create or update a typed edge (launch, ui_action, environment_change, dataset_change).")
    p_edge.add_argument("--map", required=True)
    p_edge.add_argument("--edge-id", required=True)
    p_edge.add_argument("--kind", required=True, choices=list(VALID_EDGE_KINDS))
    p_edge.add_argument("--from-node", required=True)
    p_edge.add_argument("--to-node", required=True)
    p_edge.add_argument("--action", default=None)
    p_edge.add_argument("--surface-json", default=None)
    p_edge.add_argument("--delta-json", default=None)
    p_edge.add_argument("--dataset-id", default=None)
    p_edge.add_argument("--behavior-ids", default=None)
    p_edge.add_argument("--status", default="pending", choices=list(VALID_EDGE_STATUSES))
    p_edge.add_argument("--source-capture", default=None)
    p_edge.add_argument("--source-capture-json", default=None)
    p_edge.add_argument("--initial-capture", default=None)
    p_edge.add_argument("--initial-capture-json", default=None)
    p_edge.add_argument("--final-capture", default=None)
    p_edge.add_argument("--final-capture-json", default=None)

    p_del_edge = sub.add_parser("delete-edge", help="Delete an edge while preserving reachability from 'entry'.")
    p_del_edge.add_argument("--map", required=True)
    p_del_edge.add_argument("--edge-id", required=True)
    p_del_edge.add_argument("--prune-orphan-nodes", action="store_true")

    p_cap = sub.add_parser("record-capture", help="Attach source_capture, initial_capture, or final_capture to an edge.")
    p_cap.add_argument("--map", required=True)
    p_cap.add_argument("--edge-id", required=True)
    p_cap.add_argument("--slot", required=True, choices=["source_capture", "initial_capture", "final_capture"])
    p_cap.add_argument("--capture", default=None, help="Single frame path string.")
    p_cap.add_argument("--capture-json", default=None, help="Structured capture span JSON object or file.")
    p_cap.add_argument("--overwrite", action="store_true")

    p_st = sub.add_parser("set-edge-status", help="Set status on an edge after checking behavior and defect guards.")
    p_st.add_argument("--map", required=True)
    p_st.add_argument("--edge-id", required=True)
    p_st.add_argument("--status", required=True, choices=list(VALID_EDGE_STATUSES))

    p_val = sub.add_parser("validate", help="Validate single-root reachability from 'entry' and schema invariants.")
    p_val.add_argument("--map", required=True)

    p_sum = sub.add_parser("summary", help="Print JSON summary of exploration_map.json v2.")
    p_sum.add_argument("--map", required=True)
    return parser


def cli_main(argv: list[str] | None = None) -> int:
    args = build_exploration_map_parser().parse_args(argv)
    try:
        if args.command == "init":
            out = init_exploration_map(args.map, force=args.force)
        elif args.command == "upsert-node":
            out = upsert_node(
                args.map,
                node_id=args.node_id,
                screen=args.screen,
                title=args.title,
                environment=_parse_json_object(args.environment_json, "--environment-json"),
                dataset_id=args.dataset_id,
            )
        elif args.command == "delete-node":
            out = delete_node(args.map, args.node_id)
        elif args.command == "upsert-edge":
            out = upsert_edge(
                args.map,
                edge_id=args.edge_id,
                kind=args.kind,
                from_node=args.from_node,
                to_node=args.to_node,
                action=args.action,
                surface=_parse_json_object(args.surface_json, "--surface-json"),
                delta=_parse_json_object(args.delta_json, "--delta-json"),
                dataset_id=args.dataset_id,
                behavior_ids=_split_csv(args.behavior_ids),
                status=args.status,
                source_capture=_parse_capture_arg(args.source_capture, args.source_capture_json, default=_UNSET),
                initial_capture=_parse_capture_arg(args.initial_capture, args.initial_capture_json, default=_UNSET),
                final_capture=_parse_capture_arg(args.final_capture, args.final_capture_json, default=_UNSET),
            )
        elif args.command == "delete-edge":
            out = delete_edge(args.map, args.edge_id, prune_orphan_nodes=args.prune_orphan_nodes)
        elif args.command == "record-capture":
            cap = _parse_capture_arg(args.capture, args.capture_json)
            if cap is None:
                raise ValueError("record-capture requires --capture or --capture-json.")
            out = record_edge_capture(args.map, edge_id=args.edge_id, slot=args.slot, capture=cap, overwrite=args.overwrite)
        elif args.command == "set-edge-status":
            out = set_edge_status(args.map, args.edge_id, args.status)
        elif args.command == "validate":
            diag = validate_map(args.map)
            print(json.dumps(diag, indent=2))
            return 0 if diag["valid"] else 2
        elif args.command == "summary":
            out = summarize_map(args.map)
        else:
            return 1
        print(json.dumps(out, indent=2))
        return 0
    except (ValueError, KeyError, FileNotFoundError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
