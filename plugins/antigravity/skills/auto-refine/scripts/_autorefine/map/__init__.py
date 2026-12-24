"""Exploration state graph (`exploration_map.json` v2): permanent virtual `entry`, state nodes, and typed edges."""

from __future__ import annotations

from _autorefine.map.state_graph import (
    delete_edge,
    delete_node,
    init_exploration_map,
    record_edge_capture,
    set_edge_status,
    sync_edge_status_from_behaviors,
    upsert_edge,
    upsert_node,
)
from _autorefine.map.state_graph import (
    ENTRY_NODE_ID,
    MAP_SCHEMA_VERSION,
    VALID_EDGE_KINDS,
    VALID_EDGE_STATUSES,
    VALID_NODE_KINDS,
    VALID_SURFACE_KINDS,
    clean_behavior_id_list,
    extract_capture_frames,
    extract_capture_settled_frame,
    find_edge,
    find_node,
    load_map,
    normalize_capture_ref,
    normalize_surface,
    save_map,
    validate_screen_id,
)
from _autorefine.map.state_graph import summarize_map
from _autorefine.map.state_graph import reachable_from_entry, validate_map, validate_map_data

__all__ = [
    "ENTRY_NODE_ID",
    "MAP_SCHEMA_VERSION",
    "VALID_EDGE_KINDS",
    "VALID_EDGE_STATUSES",
    "VALID_NODE_KINDS",
    "VALID_SURFACE_KINDS",
    "clean_behavior_id_list",
    "delete_edge",
    "delete_node",
    "extract_capture_frames",
    "extract_capture_settled_frame",
    "find_edge",
    "find_node",
    "init_exploration_map",
    "load_map",
    "normalize_capture_ref",
    "normalize_surface",
    "reachable_from_entry",
    "record_edge_capture",
    "save_map",
    "set_edge_status",
    "summarize_map",
    "sync_edge_status_from_behaviors",
    "upsert_edge",
    "upsert_node",
    "validate_map",
    "validate_map_data",
    "validate_screen_id",
]
