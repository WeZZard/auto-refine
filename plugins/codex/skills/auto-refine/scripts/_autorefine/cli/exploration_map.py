"""Command-line interface for `exploration_map.json` v2 single-root state graphs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from _autorefine.map import (
    VALID_EDGE_KINDS,
    VALID_EDGE_STATUSES,
    delete_edge,
    delete_node,
    init_exploration_map,
    record_edge_capture,
    set_edge_status,
    summarize_map,
    upsert_edge,
    upsert_node,
    validate_map,
)
from _autorefine.map.state_graph import _UNSET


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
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


def main() -> int:
    args = build_parser().parse_args()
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
