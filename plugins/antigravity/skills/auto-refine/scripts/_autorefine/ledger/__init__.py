"""Observed behavior ledger (`behaviors.json`), standalone defect ledger (`defects.json`), and plain-language rules."""

from __future__ import annotations

from _autorefine.ledger.behaviors import (
    BEHAVIORS_SCHEMA_VERSION,
    CLI_MUTABLE_BEHAVIOR_STATUSES,
    VALID_BEHAVIOR_STATUSES,
    init_behaviors_file,
    record_app_observation,
    record_behavior_verdict,
    summarize_behaviors,
    upsert_behavior,
)
from _autorefine.ledger.defects import (
    DEFECTS_SCHEMA_VERSION,
    VALID_ANNOTATION_SIDES,
    VALID_ANNOTATION_SOURCES,
    VALID_DEFECT_CATEGORIES,
    VALID_DEFECT_SEVERITIES,
    VALID_DEFECT_STATUSES,
    init_defects_file,
    load_defects,
    normalize_annotations,
    record_defect,
    summarize_defects,
    validate_defect_status_transition,
)
from _autorefine.ledger.plain_language import validate_plain_behavior_text

__all__ = [
    "BEHAVIORS_SCHEMA_VERSION",
    "CLI_MUTABLE_BEHAVIOR_STATUSES",
    "DEFECTS_SCHEMA_VERSION",
    "VALID_ANNOTATION_SIDES",
    "VALID_ANNOTATION_SOURCES",
    "VALID_BEHAVIOR_STATUSES",
    "VALID_DEFECT_CATEGORIES",
    "VALID_DEFECT_SEVERITIES",
    "VALID_DEFECT_STATUSES",
    "init_behaviors_file",
    "init_defects_file",
    "load_defects",
    "normalize_annotations",
    "record_app_observation",
    "record_behavior_verdict",
    "record_defect",
    "summarize_behaviors",
    "summarize_defects",
    "upsert_behavior",
    "validate_defect_status_transition",
    "validate_plain_behavior_text",
]
