"""Use cases that combine several domains: finalizing a session and re-syncing with an edited prototype."""

from __future__ import annotations

from _autorefine.workflows.finalize import InvalidMapError, finalize_session
from _autorefine.workflows.resync import compute_scenario_capture_fingerprints, sync_from_previous_session

__all__ = [
    "InvalidMapError",
    "compute_scenario_capture_fingerprints",
    "finalize_session",
    "sync_from_previous_session",
]
