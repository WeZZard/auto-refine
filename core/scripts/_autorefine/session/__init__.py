"""Session brief, source locking, guidelines, capabilities, manifest, baselines, config, and pacing."""

from __future__ import annotations

from _autorefine.session.intake import (
    BASELINE_SCHEMA_VERSION,
    bank_baseline,
    collect_source_vcs_snapshot,
    compute_incremental_scope,
    record_baseline_divergence,
    resolve_baseline_path,
)
from _autorefine.session.intake import BRIEF_SCHEMA_VERSION, VALID_SOURCE_KINDS, init_or_update_brief
from _autorefine.session.intake import (
    canonical_platform_token,
    check_session_capabilities,
    classify_runtime_family,
)
from _autorefine.session.controller import (
    OPTIONAL_STRING_KEYS,
    REQUIRED_CONFIG_KEYS,
    SessionIntegrityError,
    clear_pending_config_for_sessions,
    ensure_auto_refine_gitignore,
    init_config_payload,
    resolve_active_session_state_path,
    resolve_config_path_for_status,
    validate_config_dict,
    write_active_session_pointer,
)
from _autorefine.session.intake import guideline_matches_target, save_guideline_page
from _autorefine.session.controller import (
    WRAP_UP_EXIT_CODE,
    bootstrap_session_state,
    build_initial_state,
    extend_session_state,
    record_round_state,
    record_wave_state,
    start_round_state,
    validate_policy_args,
)
from _autorefine.session.intake import MANIFEST_SCHEMA_VERSION, write_session_manifest
from _autorefine.session.controller import (
    compute_avg_round_sec,
    evaluate_session_completion,
    evaluate_state,
    inspect_session_artifacts,
)
from _autorefine.session.intake import SourceLocker, lock_source_artifact

__all__ = [
    "BASELINE_SCHEMA_VERSION",
    "BRIEF_SCHEMA_VERSION",
    "MANIFEST_SCHEMA_VERSION",
    "OPTIONAL_STRING_KEYS",
    "REQUIRED_CONFIG_KEYS",
    "SessionIntegrityError",
    "SourceLocker",
    "VALID_SOURCE_KINDS",
    "WRAP_UP_EXIT_CODE",
    "bank_baseline",
    "bootstrap_session_state",
    "build_initial_state",
    "canonical_platform_token",
    "check_session_capabilities",
    "classify_runtime_family",
    "clear_pending_config_for_sessions",
    "collect_source_vcs_snapshot",
    "compute_avg_round_sec",
    "compute_incremental_scope",
    "ensure_auto_refine_gitignore",
    "evaluate_session_completion",
    "evaluate_state",
    "extend_session_state",
    "guideline_matches_target",
    "init_config_payload",
    "init_or_update_brief",
    "inspect_session_artifacts",
    "lock_source_artifact",
    "record_baseline_divergence",
    "record_round_state",
    "record_wave_state",
    "resolve_active_session_state_path",
    "resolve_baseline_path",
    "resolve_config_path_for_status",
    "save_guideline_page",
    "start_round_state",
    "validate_config_dict",
    "validate_policy_args",
    "write_active_session_pointer",
    "write_session_manifest",
]
