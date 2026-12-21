"""Machine-local macOS execution topology configuration (`~/.config/auto-refine/macos-env.json`)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from typing import Any

LOCAL_ENV_CONFIG_PATH = os.path.join("~", ".config", "auto-refine", "macos-env.json")
LOCAL_ENV_CONFIG_ENV = "AUTO_REFINE_LOCAL_CONFIG"
CLUSTER_PROVIDERS = frozenset({"mcp-relay", "relay", "cluster", "machctl", "machine-service"})


def resolve_local_env_config_path(config_path: str | None = None) -> str:
    """Resolve per-machine environment config path outside shared repository configs."""
    raw = (config_path or "").strip() or os.environ.get(LOCAL_ENV_CONFIG_ENV, "").strip() or LOCAL_ENV_CONFIG_PATH
    return os.path.abspath(os.path.expanduser(raw))


def load_local_env_config(config_path: str | None = None) -> dict[str, Any]:
    """Load machine-local macOS execution topology preferences."""
    path = resolve_local_env_config_path(config_path)
    if not os.path.isfile(path):
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


def _infer_provider_scope(mode: str, vm_provider: str | None = None) -> str:
    if mode in ("local", "physical-mac"):
        return mode
    norm = (vm_provider or "").strip().lower()
    if norm in CLUSTER_PROVIDERS or norm.startswith(("cluster", "relay", "mcp-relay")):
        return "cluster"
    return "single-host-vm"


def _build_target_key(
    mode: str,
    vm_provider: str | None = None,
    vm_target: str | None = None,
    os_version: str | None = None,
) -> str:
    scope = _infer_provider_scope(mode, vm_provider)
    return f"{mode}:{scope}:{vm_provider or ''}:{vm_target or ''}:{os_version or ''}"


def save_local_env_config(
    mode: str | None = None,
    vm_provider: str | None = None,
    vm_target: str | None = None,
    environment_fingerprint: str | None = None,
    config_path: str | None = None,
    os_version: str | None = None,
    decline_vm: bool = False,
    clear_vm_decline: bool = False,
    last_doctor_status: str | None = None,
) -> dict[str, Any]:
    """Persist machine-local macOS execution topology preferences outside the project repo."""
    if decline_vm and clear_vm_decline:
        raise ValueError("Cannot specify both decline_vm and clear_vm_decline.")

    path = resolve_local_env_config_path(config_path)
    existing = load_local_env_config(path)

    if mode is not None:
        if mode not in ("local", "isolated-vm", "physical-mac"):
            raise ValueError(f"Unsupported macOS execution mode: {mode!r}")
        resolved_mode = mode
        resolved_provider = vm_provider
        resolved_target = vm_target
        resolved_os_version = (os_version.strip() or None) if isinstance(os_version, str) else os_version
    else:
        has_mutation = any(
            (
                decline_vm,
                clear_vm_decline,
                os_version is not None,
                vm_provider is not None,
                vm_target is not None,
                environment_fingerprint is not None,
                last_doctor_status is not None,
            )
        )
        if not has_mutation:
            raise ValueError(f"Unsupported macOS execution mode: {mode!r}")
        raw_existing_mode = existing.get("macos_execution_mode")
        resolved_mode = raw_existing_mode if raw_existing_mode in ("local", "isolated-vm", "physical-mac") else "local"
        resolved_provider = vm_provider if vm_provider is not None else existing.get("vm_provider")
        resolved_target = vm_target if vm_target is not None else existing.get("vm_target")
        resolved_os_version = (
            ((os_version.strip() or None) if isinstance(os_version, str) else os_version)
            if os_version is not None
            else existing.get("os_version")
        )

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    provider_scope = _infer_provider_scope(resolved_mode, resolved_provider)
    prev_scope = existing.get("provider_scope") or _infer_provider_scope(
        str(existing.get("macos_execution_mode") or "local"), existing.get("vm_provider")
    )
    target_key = _build_target_key(resolved_mode, resolved_provider, resolved_target, resolved_os_version)
    resolved_fp = (
        environment_fingerprint
        or (
            existing.get("environment_fingerprint")
            if mode is None and os_version is None and vm_provider is None and vm_target is None
            else None
        )
        or target_key
    )

    existing_targets = existing.get("targets")
    targets: dict[str, Any] = dict(existing_targets) if isinstance(existing_targets, dict) else {}
    prev_target = targets.get(target_key) if isinstance(targets.get(target_key), dict) else {}
    scope_migrated = bool(
        resolved_mode == "isolated-vm" and existing and prev_scope != provider_scope and target_key not in targets
    )
    resolved_doctor_status = (
        last_doctor_status
        if last_doctor_status is not None
        else (None if scope_migrated else prev_target.get("last_doctor_status"))
    )
    migration_recheck_required = (
        False
        if last_doctor_status is not None
        else (True if scope_migrated else bool(prev_target.get("migration_recheck_required", False)))
    )

    targets[target_key] = {
        "macos_execution_mode": resolved_mode,
        "provider_scope": provider_scope,
        "vm_provider": resolved_provider,
        "vm_target": resolved_target,
        "os_version": resolved_os_version,
        "environment_fingerprint": resolved_fp,
        "last_doctor_status": resolved_doctor_status,
        "migration_recheck_required": migration_recheck_required,
        "updated_at_utc": now_utc,
    }

    payload: dict[str, Any] = dict(existing)
    payload.update(
        {
            "macos_execution_mode": resolved_mode,
            "provider_scope": provider_scope,
            "vm_provider": resolved_provider,
            "vm_target": resolved_target,
            "os_version": resolved_os_version,
            "environment_fingerprint": resolved_fp,
            "last_doctor_status": resolved_doctor_status,
            "migration_recheck_required": migration_recheck_required,
            "updated_at_utc": now_utc,
            "targets": targets,
        }
    )

    if decline_vm:
        payload["declined_vm_recommendation"] = True
        payload["declined_vm_at_utc"] = now_utc
    elif clear_vm_decline:
        payload["declined_vm_recommendation"] = False
        payload.pop("declined_vm_at_utc", None)

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    return {"config_path": path, **payload}
