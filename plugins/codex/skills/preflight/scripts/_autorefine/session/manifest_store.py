"""Auto-maintained session run manifest (`<session_dir>/manifest.json`)."""

from __future__ import annotations

import os
import re
from typing import Any

from _autorefine.common import load_json, save_json, utc_now_iso

MANIFEST_SCHEMA_VERSION = 1
_RUN_DIR_RE = re.compile(r"^run-([1-9][0-9]*)$")


def _rel_if_file(session_abs: str, rel_path: str) -> str | None:
    full = os.path.join(session_abs, rel_path)
    return rel_path if os.path.isfile(full) else None


def write_session_manifest(
    session_dir: str,
    *,
    baseline_ref: str | None = None,
) -> dict[str, Any]:
    """Scan `<session_dir>` and write `<session_dir>/manifest.json` indexing all ephemeral artifacts."""
    session_abs = os.path.abspath(session_dir)
    os.makedirs(session_abs, exist_ok=True)
    manifest_path = os.path.join(session_abs, "manifest.json")

    prev: dict[str, Any] = {}
    if os.path.isfile(manifest_path):
        try:
            prev = load_json(manifest_path)
        except (OSError, ValueError):
            prev = {}

    datasets_dir = os.path.join(session_abs, "source", "datasets")
    datasets: list[str] = []
    if os.path.isdir(datasets_dir):
        for fn in sorted(os.listdir(datasets_dir)):
            if fn.endswith(".json") and not fn.startswith("."):
                datasets.append(f"source/datasets/{fn}")

    capture_runs: list[tuple[int, str]] = []
    for entry in os.listdir(session_abs):
        m = _RUN_DIR_RE.match(entry)
        if m:
            rm = os.path.join(session_abs, entry, "run_manifest.json")
            if os.path.isfile(rm):
                capture_runs.append((int(m.group(1)), f"{entry}/run_manifest.json"))
    capture_runs.sort(key=lambda item: item[0])

    resolved_baseline_ref = baseline_ref if baseline_ref is not None else prev.get("baseline_ref")
    artifacts: dict[str, Any] = {
        "brief": _rel_if_file(session_abs, "brief.json"),
        "state": _rel_if_file(session_abs, "state.json"),
        "source_lock": _rel_if_file(session_abs, "source/lock_manifest.json"),
        "environment": _rel_if_file(session_abs, "source/environment.json"),
        "data_schema": _rel_if_file(session_abs, "source/data_schema.json"),
        "datasets": datasets,
        "data_flow": _rel_if_file(session_abs, "source/data_flow.json"),
        "behaviors": _rel_if_file(session_abs, "behaviors.json"),
        "exploration_map": _rel_if_file(session_abs, "exploration_map.json"),
        "defects": _rel_if_file(session_abs, "defects.json"),
        "capture_runs": [rel for _, rel in capture_runs],
        "report": _rel_if_file(session_abs, "report/manifest.json"),
    }

    payload: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "session_id": os.path.basename(session_abs),
        "updated_at": utc_now_iso(),
        "baseline_ref": resolved_baseline_ref,
        "artifacts": artifacts,
    }
    save_json(manifest_path, payload)
    return payload
