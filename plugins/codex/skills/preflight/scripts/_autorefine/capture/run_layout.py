"""Shared run-directory manifest, project config lookup, and probe-init inspection helpers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
from typing import Any

from _autorefine.common.slugs import allocate_session_and_run


def init_session_and_run(
    runs_root: str,
    task: str,
    product: str,
    platform: str,
    tz_name: str = "UTC",
    session_dir: str | None = None,
    device: str = "",
) -> dict[str, Any]:
    """Initialize a session directory (if needed) and allocate its next `run-N` directory."""
    return allocate_session_and_run(
        runs_root=runs_root,
        task=task,
        product=product,
        platform=platform,
        tz_name=tz_name,
        session_dir=session_dir,
        device=device,
    )


def load_project_config_defaults(config_path: str | None = None, start_dir: str | None = None) -> dict[str, Any]:
    """Load project defaults from `--project-config` or `.auto-refine/config.json` walking upward from CWD."""
    candidates: list[str] = []
    if config_path:
        candidates.append(os.path.abspath(os.path.expanduser(config_path)))
    else:
        cur = os.path.abspath(start_dir or os.getcwd())
        while True:
            candidates.append(os.path.join(cur, ".auto-refine", "config.json"))
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

    for cand in candidates:
        if os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return {"config_path": cand, **data}
            except (OSError, ValueError):
                return {}
    return {}


def load_or_init_manifest(run_dir: str, platform: str = "ios", udid: str = "") -> dict[str, Any]:
    """Load `run_manifest.json` from `run_dir` or construct an initial manifest object."""
    manifest_path = os.path.join(run_dir, "run_manifest.json")
    if os.path.isfile(manifest_path):
        with open(manifest_path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    run_abs = os.path.abspath(run_dir)
    base = os.path.basename(run_abs)
    m = re.match(r"^run-([1-9][0-9]*)$", base)
    run_index = int(m.group(1)) if m else 1
    session_dir = os.path.dirname(run_abs)
    return {
        "session_id": os.path.basename(session_dir),
        "session_dir": session_dir,
        "run_index": run_index,
        "run_dir": run_abs,
        "platform": platform,
        "device": udid,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cases": [],
    }


def has_valid_probe_init(probe_log_path: str) -> bool:
    """Return True when `probe_log_path` exists and contains at least one valid `probe_init` event."""
    if not os.path.isfile(probe_log_path):
        return False
    with open(probe_log_path, "r", encoding="utf-8") as fh:
        for raw in fh:
            s = raw.strip()
            if not s:
                continue
            try:
                ev = json.loads(s)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("type") == "probe_init":
                return True
    return False
