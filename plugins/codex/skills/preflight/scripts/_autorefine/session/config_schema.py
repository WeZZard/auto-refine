"""Project configuration schema (`.auto-refine/config.json`) and active session pointers."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json, save_json, slugify

REQUIRED_CONFIG_KEYS = (
    "app_name",
    "platform",
    "design_principles",
    "ui_test_command",
    "full_test_command",
)

OPTIONAL_STRING_KEYS = (
    "record_command",
    "hig_standard",
    "auditor_model",
    "auditor_reasoning_effort",
    "static_check_command",
    "deploy_command",
    "ledger_path",
)


def _find_auto_refine_root(path: str) -> str | None:
    cur = os.path.abspath(path)
    while True:
        if os.path.basename(cur) == ".auto-refine":
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def ensure_auto_refine_gitignore(path: str) -> str | None:
    """Ensure `<auto_refine_root>/.gitignore` exists containing `*\\n` without overwriting custom rules."""
    auto_refine_root = _find_auto_refine_root(path)
    if auto_refine_root is None:
        return None
    os.makedirs(auto_refine_root, exist_ok=True)
    gitignore_path = os.path.join(auto_refine_root, ".gitignore")
    if os.path.lexists(gitignore_path):
        return gitignore_path
    try:
        with open(gitignore_path, "x", encoding="utf-8") as fh:
            fh.write("*\n")
    except FileExistsError:
        pass
    return gitignore_path


def write_active_session_pointer(state_path: str, now_iso: str) -> str | None:
    """Record active session `state_path` in `<auto_refine_root>/active_session.json`."""
    auto_refine_root = _find_auto_refine_root(state_path)
    if auto_refine_root is None:
        return None
    ptr_path = os.path.join(auto_refine_root, "active_session.json")
    save_json(ptr_path, {"state_path": os.path.abspath(state_path), "updated_at": now_iso})
    return ptr_path


def resolve_active_session_state_path(start_dir: str | None = None) -> str | None:
    """Walk upward from `start_dir` (default CWD) to locate an active `.auto-refine` session `state.json`."""
    cur = os.path.abspath(start_dir or os.getcwd())
    while True:
        candidate_root = os.path.join(cur, ".auto-refine")
        ptr_path = os.path.join(candidate_root, "active_session.json")
        if os.path.isfile(ptr_path):
            try:
                data = load_json(ptr_path)
            except (OSError, ValueError):
                data = {}
            raw_sp = data.get("state_path") if isinstance(data, dict) else None
            if isinstance(raw_sp, str) and raw_sp.strip():
                resolved = os.path.abspath(raw_sp if os.path.isabs(raw_sp) else os.path.join(candidate_root, raw_sp))
                if os.path.isfile(resolved):
                    return resolved
        direct_state = os.path.join(candidate_root, "state.json")
        if os.path.isfile(direct_state):
            return os.path.abspath(direct_state)
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def resolve_config_path_for_status(state_path: str, stored_config_path: str | None) -> str | None:
    if not stored_config_path:
        return None
    if os.path.isabs(stored_config_path):
        return stored_config_path
    return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(state_path)), stored_config_path))


def validate_config_dict(cfg: dict[str, Any]) -> list[str]:
    """Return a list of schema validation errors (empty list means valid)."""
    errors: list[str] = []
    for key in REQUIRED_CONFIG_KEYS:
        val = cfg.get(key)
        if key == "design_principles":
            if not isinstance(val, list) or not [x for x in val if isinstance(x, str) and x.strip()]:
                errors.append("'design_principles' must be a non-empty list of strings")
        else:
            if not isinstance(val, str) or not val.strip():
                errors.append(f"'{key}' must be a non-empty string")

    if "target_devices" in cfg and cfg["target_devices"] is not None:
        devices = cfg["target_devices"]
        if not isinstance(devices, list) or not all(isinstance(x, str) and x.strip() for x in devices):
            errors.append("'target_devices' must be a list of non-empty strings when provided")

    for key in OPTIONAL_STRING_KEYS:
        if key in cfg and cfg[key] is not None:
            val = cfg[key]
            if not isinstance(val, str):
                errors.append(f"'{key}' must be a string or null when provided")
            elif key in ("record_command", "auditor_model", "auditor_reasoning_effort") and not val.strip():
                errors.append(f"'{key}' must be a non-empty string or null")
    return errors


def init_config_payload(
    *,
    app_name: str,
    platform: str,
    target_devices: str,
    hig_standard: str,
    principles: list[str],
    auditor_model: str | None,
    auditor_reasoning_effort: str | None,
    record_command: str | None,
    ui_test_command: str,
    full_test_command: str,
    static_check_command: str | None,
    deploy_command: str | None,
    ledger_path: str | None,
    ledger_target: str | None,
) -> dict[str, Any]:
    resolved_ledger = (
        ledger_path
        if ledger_path
        else (f"playtest-ledger-{slugify(ledger_target, 'target')}.md" if ledger_target else "playtest-ledger.md")
    )
    normalized_auditor_model = (
        auditor_model.strip() if isinstance(auditor_model, str) and auditor_model.strip() else None
    )
    normalized_effort = (
        auditor_reasoning_effort.strip()
        if isinstance(auditor_reasoning_effort, str) and auditor_reasoning_effort.strip()
        else None
    )
    return {
        "app_name": app_name,
        "platform": platform,
        "target_devices": [x.strip() for x in target_devices.split(",") if x.strip()],
        "hig_standard": hig_standard,
        "design_principles": [p for p in principles if p.strip()],
        "auditor_model": normalized_auditor_model,
        "auditor_reasoning_effort": normalized_effort,
        "record_command": record_command,
        "ui_test_command": ui_test_command,
        "full_test_command": full_test_command,
        "static_check_command": static_check_command,
        "deploy_command": deploy_command,
        "ledger_path": resolved_ledger,
    }
