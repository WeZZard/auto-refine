"""Cross-domain workflows: session finalization."""

from __future__ import annotations

from _autorefine.workflows.finalize import InvalidMapError, finalize_session

__all__ = [
    "InvalidMapError",
    "finalize_session",
]
