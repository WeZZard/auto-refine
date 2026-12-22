"""Project configuration schema (`.auto-refine/config.json`) and active session pointers."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json, locked_file, save_json, slugify


class SessionIntegrityError(RuntimeError):
    """Raised when session ledgers, pointers, or capability gates fail closed."""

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


def write_active_session_pointer(
    state_path: str,
    now_iso: str,
    *,
    finalized: bool = False,
) -> str | None:
    """Record active session `state_path` in `<auto_refine_root>/active_session.json`."""
    auto_refine_root = _find_auto_refine_root(state_path)
    if auto_refine_root is None:
        return None
    ptr_path = os.path.join(auto_refine_root, "active_session.json")
    save_json(
        ptr_path,
        {
            "state_path": os.path.abspath(state_path),
            "updated_at": now_iso,
            "finalized": bool(finalized),
        },
    )
    return ptr_path


def _list_unfinalized_run_states(auto_refine_root: str) -> list[str]:
    runs_dir = os.path.join(auto_refine_root, "runs")
    if not os.path.isdir(runs_dir):
        return []
    active_states: list[str] = []
    for entry in sorted(os.listdir(runs_dir)):
        if entry.startswith("."):
            continue
        st_path = os.path.join(runs_dir, entry, "state.json")
        if not os.path.isfile(st_path):
            continue
        try:
            st_data = load_json(st_path)
        except (OSError, ValueError):
            active_states.append(os.path.abspath(st_path))
            continue
        if isinstance(st_data, dict) and not st_data.get("finalized_at"):
            active_states.append(os.path.abspath(st_path))
    return active_states


def resolve_active_session_state_path(start_dir: str | None = None) -> str | None:
    """Walk upward from `start_dir` (default CWD) to locate a single unfinalized `.auto-refine` session `state.json`."""
    cur = os.path.abspath(start_dir or os.getcwd())
    while True:
        candidate_root = os.path.join(cur, ".auto-refine")
        unfinalized = _list_unfinalized_run_states(candidate_root)
        if len(unfinalized) > 1:
            names = [os.path.basename(os.path.dirname(p)) for p in unfinalized]
            raise SessionIntegrityError(
                f"Multiple unfinalized sessions exist under '{os.path.join(candidate_root, 'runs')}' "
                f"({names}); pass --session-dir or --state explicitly."
            )

        ptr_path = os.path.join(candidate_root, "active_session.json")
        if os.path.isfile(ptr_path):
            try:
                data = load_json(ptr_path)
            except (OSError, ValueError) as exc:
                raise SessionIntegrityError(f"Corrupted active_session.json at {ptr_path}: {exc}") from exc
            raw_sp = data.get("state_path") if isinstance(data, dict) else None
            if not isinstance(raw_sp, str) or not raw_sp.strip():
                raise SessionIntegrityError(f"Invalid active_session.json at {ptr_path}: missing 'state_path'.")
            resolved = os.path.abspath(raw_sp if os.path.isabs(raw_sp) else os.path.join(candidate_root, raw_sp))
            if not os.path.isfile(resolved):
                raise SessionIntegrityError(
                    f"Active session state file referenced by {ptr_path} does not exist: {resolved}"
                )
            try:
                st_obj = load_json(resolved)
            except (OSError, ValueError) as exc:
                raise SessionIntegrityError(f"Corrupted state.json at {resolved}: {exc}") from exc
            if bool(data.get("finalized")) or (isinstance(st_obj, dict) and st_obj.get("finalized_at")):
                raise SessionIntegrityError(
                    f"Active session at '{os.path.dirname(resolved)}' is already finalized; "
                    "bootstrap a new session or pass --session-dir explicitly."
                )
            return resolved

        direct_state = os.path.join(candidate_root, "state.json")
        if os.path.isfile(direct_state):
            try:
                direct_obj = load_json(direct_state)
            except (OSError, ValueError) as exc:
                raise SessionIntegrityError(f"Corrupted state.json at {direct_state}: {exc}") from exc
            if isinstance(direct_obj, dict) and direct_obj.get("finalized_at"):
                raise SessionIntegrityError(
                    f"Session at '{candidate_root}' is already finalized; pass --state explicitly."
                )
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


def clear_pending_config_for_sessions(config_path: str) -> list[str]:
    """Clear `config_pending` on any session `state.json` waiting on `config_path`."""
    cfg_abs = os.path.abspath(config_path)
    auto_refine_root = _find_auto_refine_root(cfg_abs)
    if auto_refine_root is None or not os.path.isdir(auto_refine_root):
        return []

    candidate_states: list[str] = []
    direct = os.path.join(auto_refine_root, "state.json")
    if os.path.isfile(direct):
        candidate_states.append(os.path.abspath(direct))
    ptr_path = os.path.join(auto_refine_root, "active_session.json")
    if os.path.isfile(ptr_path):
        try:
            ptr_data = load_json(ptr_path)
            raw_sp = ptr_data.get("state_path") if isinstance(ptr_data, dict) else None
            if isinstance(raw_sp, str) and raw_sp.strip():
                resolved_ptr = os.path.abspath(
                    raw_sp if os.path.isabs(raw_sp) else os.path.join(auto_refine_root, raw_sp)
                )
                if os.path.isfile(resolved_ptr) and resolved_ptr not in candidate_states:
                    candidate_states.append(resolved_ptr)
        except (OSError, ValueError):
            pass

    runs_dir = os.path.join(auto_refine_root, "runs")
    if os.path.isdir(runs_dir):
        for entry in sorted(os.listdir(runs_dir)):
            st_cand = os.path.abspath(os.path.join(runs_dir, entry, "state.json"))
            if os.path.isfile(st_cand) and st_cand not in candidate_states:
                candidate_states.append(st_cand)

    cleared: list[str] = []
    for st_path in candidate_states:
        try:
            with locked_file(st_path):
                st_data = load_json(st_path)
                if not isinstance(st_data, dict) or not st_data.get("config_pending"):
                    continue
                resolved_cfg = resolve_config_path_for_status(st_path, st_data.get("config_path"))
                if resolved_cfg and os.path.abspath(resolved_cfg) == cfg_abs:
                    st_data["config_pending"] = False
                    save_json(st_path, st_data)
                    cleared.append(st_path)
        except (OSError, ValueError):
            continue
    return cleared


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
