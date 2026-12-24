"""Project config schema, pacing evaluation, and session lifecycle operations (Layer 3)."""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
from typing import Any
from zoneinfo import ZoneInfo

from _autorefine.common import (
    allocate_session_and_run,
    ensure_auto_refine_gitignore,
    load_json,
    locked_file,
    parse_clock_or_iso,
    resolve_now,
    save_json,
    slugify,
)
from _autorefine.ledger import init_defects_file, summarize_behaviors, summarize_defects
from _autorefine.map import init_exploration_map, load_map
from _autorefine.session.intake import (
    compute_incremental_scope,
    init_or_update_brief,
    lock_source_artifact,
    resolve_baseline_path,
    write_session_manifest,
)

# --- session/config_schema.py ---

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


# --- session/pacing.py ---

def compute_avg_round_sec(
    history: list[dict[str, Any]],
    default_sec: float,
    created_at_iso: str | None = None,
    tz: ZoneInfo | None = None,
) -> float:
    """Compute moving-average round duration from explicit durations or recorded timestamps."""
    durations: list[float] = []
    for entry in history:
        raw = entry.get("total_duration_sec")
        if raw is None:
            raw = entry.get("duration_sec")
        if raw is not None and float(raw) > 0:
            durations.append(float(raw))
    if durations:
        recent = durations[-8:]
        return sum(recent) / len(recent)

    if history and created_at_iso:
        zone = tz or ZoneInfo("UTC")
        try:
            created_dt = parse_clock_or_iso(str(created_at_iso), zone, dt.datetime.now(zone))
            recorded_dts = [
                parse_clock_or_iso(str(entry["recorded_at"]), zone, created_dt)
                for entry in history
                if entry.get("recorded_at")
            ]
            if recorded_dts:
                elapsed = (max(recorded_dts) - created_dt).total_seconds()
                if elapsed > 0.0:
                    return elapsed / len(history)
        except ValueError:
            pass
    return default_sec


def inspect_session_artifacts(session_dir: str) -> dict[str, Any]:
    """Inspect `brief.json`, `behaviors.json`, `defects.json`, and `exploration_map.json` v2."""
    s_abs = os.path.abspath(session_dir)
    brief_path = os.path.join(s_abs, "brief.json")
    behaviors_path = os.path.join(s_abs, "behaviors.json")
    defects_path = os.path.join(s_abs, "defects.json")
    map_path = os.path.join(s_abs, "exploration_map.json")

    brief: dict[str, Any] | None = None
    if os.path.isfile(brief_path):
        try:
            brief = load_json(brief_path)
        except (OSError, ValueError) as exc:
            raise SessionIntegrityError(f"Corrupted brief.json at {brief_path}: {exc}") from exc
        caps = brief.get("capabilities")
        if isinstance(caps, dict) and caps.get("ready") is False:
            reasons = "; ".join(str(r) for r in (caps.get("reasons") or [])) or "capability check failed"
            raise SessionIntegrityError(f"Capture capability gate failed: {reasons}")

    beh_summary: dict[str, Any] | None = None
    if os.path.isfile(behaviors_path):
        try:
            beh_summary = summarize_behaviors(behaviors_path)
        except (OSError, ValueError) as exc:
            raise SessionIntegrityError(f"Corrupted behaviors.json at {behaviors_path}: {exc}") from exc

    def_summary: dict[str, Any] | None = None
    if os.path.isfile(defects_path):
        try:
            def_summary = summarize_defects(defects_path)
        except (OSError, ValueError) as exc:
            raise SessionIntegrityError(f"Corrupted defects.json at {defects_path}: {exc}") from exc

    map_edge_summary: dict[str, int] | None = None
    if os.path.isfile(map_path):
        try:
            map_data = load_map(map_path)
            edges = [e for e in (map_data.get("edges") or []) if isinstance(e, dict)]
            map_edge_summary = {
                "total": len(edges),
                "passed": sum(1 for e in edges if e.get("status") == "passed"),
                "pending_or_active": sum(1 for e in edges if e.get("status") in ("pending", "in_progress")),
            }
        except (OSError, ValueError) as exc:
            raise SessionIntegrityError(f"Corrupted exploration_map.json at {map_path}: {exc}") from exc

    source = (brief or {}).get("source") or {}
    is_paired = bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype")
    has_source_tracking = bool(is_paired or (beh_summary and beh_summary.get("total", 0) > 0))
    return {
        "brief": brief,
        "is_paired": is_paired,
        "has_source_tracking": has_source_tracking,
        "beh_summary": beh_summary,
        "def_summary": def_summary,
        "map_edge_summary": map_edge_summary,
    }


def evaluate_state(
    state: dict[str, Any],
    now_override: str | None = None,
    for_wave: bool = False,
    session_dir: str | None = None,
) -> dict[str, Any]:
    """Single authoritative evaluator for stop policy, deadline buffer, capability gates, and behavior completion."""
    tz = ZoneInfo(state.get("timezone") or "UTC")
    now = resolve_now(now_override, tz)
    mode = state["mode"]
    target_rounds = state.get("target_rounds")
    wave_size = int(state.get("wave_size") or 5)
    history = state.get("rounds", [])
    passed_rounds = sum(1 for r in history if r.get("status") == "pass")
    avg_round_sec = compute_avg_round_sec(
        history,
        float(state.get("default_round_sec") or 180.0),
        created_at_iso=state.get("created_at"),
        tz=tz,
    )

    deadline_iso = state.get("deadline")
    cutoff_iso = state.get("cutoff")
    seconds_to_cutoff: float | None = None
    estimated_additional: int | None = None
    if cutoff_iso:
        cutoff_dt = dt.datetime.fromisoformat(cutoff_iso).astimezone(tz)
        seconds_to_cutoff = (cutoff_dt - now).total_seconds()
        estimated_additional = max(0, int(seconds_to_cutoff // max(30.0, avg_round_sec)))

    action = "continue"
    reason = "within_budget"
    recommended_wave_size = wave_size

    if mode == "rounds":
        assert target_rounds is not None
        remaining = max(0, int(target_rounds) - passed_rounds)
        if remaining == 0:
            action, reason, recommended_wave_size = "wrap_up", f"target_rounds_reached ({passed_rounds}/{target_rounds})", 0
        else:
            recommended_wave_size = min(wave_size, remaining)
    elif mode == "until":
        assert seconds_to_cutoff is not None
        if seconds_to_cutoff <= 0:
            action, reason, recommended_wave_size = "wrap_up", "cutoff_reached", 0
        elif seconds_to_cutoff < avg_round_sec:
            action, reason, recommended_wave_size = "wrap_up", "insufficient_time_for_one_round", 0
        else:
            recommended_wave_size = min(wave_size, max(1, estimated_additional or 1))
    elif mode == "hybrid":
        assert target_rounds is not None and seconds_to_cutoff is not None
        if passed_rounds >= int(target_rounds):
            if seconds_to_cutoff <= 0:
                action, reason, recommended_wave_size = "wrap_up", f"target_rounds_and_cutoff_reached ({passed_rounds}/{target_rounds})", 0
            elif seconds_to_cutoff < avg_round_sec:
                action, reason, recommended_wave_size = "wrap_up", "target_rounds_met_insufficient_time_for_more", 0
            else:
                reason = "extending_until_cutoff"
                recommended_wave_size = min(wave_size, max(1, estimated_additional or 1))
        elif seconds_to_cutoff <= 0:
            action, reason, recommended_wave_size = "wrap_up", f"cutoff_reached_before_target ({passed_rounds}/{target_rounds})", 0
        elif seconds_to_cutoff < avg_round_sec:
            action, reason, recommended_wave_size = "wrap_up", f"insufficient_time_before_target ({passed_rounds}/{target_rounds})", 0
        else:
            remaining = int(target_rounds) - passed_rounds
            affordable = max(1, int(seconds_to_cutoff // max(30.0, avg_round_sec)))
            recommended_wave_size = min(wave_size, remaining, affordable)
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    completion_extra: dict[str, Any] = {}
    if session_dir:
        artifacts = inspect_session_artifacts(session_dir)
        beh_summary = artifacts["beh_summary"]
        def_summary = artifacts["def_summary"]
        is_paired = artifacts["is_paired"]
        allow_zero_beh = bool(state.get("incremental_zero_behavior_delta"))
        open_defects = int((def_summary or {}).get("open_count") or 0)

        if artifacts["has_source_tracking"]:
            tot_beh = int(beh_summary["total"]) if beh_summary else 0
            impl_beh = int(beh_summary["implemented_count"]) if beh_summary else 0
            rem_beh = int(beh_summary["remaining_count"]) if beh_summary else 0
            behaviors_ready = (
                allow_zero_beh
                if (is_paired and tot_beh == 0)
                else (bool(beh_summary and beh_summary["all_implemented"]) if tot_beh > 0 else True)
            )
            defects_ready = open_defects == 0

            if not (behaviors_ready and defects_ready):
                if action == "wrap_up" and mode == "rounds":
                    action = "continue"
                    if is_paired and tot_beh == 0 and not allow_zero_beh:
                        reason = "behaviors_not_recorded_yet"
                    elif not behaviors_ready:
                        reason = f"behaviors_incomplete ({impl_beh}/{tot_beh} implemented)"
                    else:
                        reason = f"open_defects_remaining ({open_defects})"
                    recommended_wave_size = min(wave_size, max(1, rem_beh or open_defects or 1))
                    completion_status = "in_progress"
                elif action == "wrap_up":
                    completion_status = "incomplete"
                else:
                    completion_status = "in_progress"
            else:
                completion_status = "complete" if action == "wrap_up" else "in_progress"

            completion_extra = {
                "completion_status": completion_status,
                "behaviors_implemented": impl_beh,
                "behaviors_total": tot_beh,
                "behaviors_remaining": rem_beh,
                "open_defects": open_defects,
            }
            if beh_summary and not behaviors_ready and completion_status == "incomplete":
                completion_extra["missing_behaviors"] = beh_summary["missing_behaviors"]
        elif open_defects > 0:
            completion_extra["open_defects"] = open_defects

    if not for_wave and action == "continue":
        recommended_wave_size = 1

    out: dict[str, Any] = {
        "action": action,
        "reason": reason,
        "mode": mode,
        "timezone": str(tz),
        "now": now.isoformat(),
        "deadline": deadline_iso,
        "cutoff": cutoff_iso,
        "passed_rounds": passed_rounds,
        "target_rounds": target_rounds,
        "banked_waves": len(state.get("waves", [])),
        "seconds_to_cutoff": round(seconds_to_cutoff, 1) if seconds_to_cutoff is not None else None,
        "avg_round_sec": round(avg_round_sec, 1),
        "estimated_additional_rounds": estimated_additional,
        "recommended_wave_size": recommended_wave_size,
    }
    out.update(completion_extra)
    return out


def evaluate_session_completion(session_dir: str, now_override: str | None = None) -> dict[str, Any]:
    """Evaluate session completion status for report rendering and finalizers."""
    s_abs = os.path.abspath(session_dir)
    state_path = os.path.join(s_abs, "state.json")
    if os.path.isfile(state_path):
        state = load_json(state_path)
        ev = evaluate_state(state, now_override=now_override, for_wave=True, session_dir=s_abs)
        status = ev.get("completion_status") or ("complete" if ev["action"] == "wrap_up" else "in_progress")
        return {"completion_status": status, "evaluation": ev}

    artifacts = inspect_session_artifacts(s_abs)
    beh_summary = artifacts["beh_summary"]
    def_summary = artifacts["def_summary"]
    if artifacts["is_paired"] and (not beh_summary or beh_summary.get("total", 0) == 0):
        return {"completion_status": "in_progress", "evaluation": None}
    if beh_summary and not beh_summary["all_implemented"]:
        return {"completion_status": "incomplete", "evaluation": None}
    if def_summary and int(def_summary.get("open_count") or 0) > 0:
        return {"completion_status": "incomplete", "evaluation": None}
    return {"completion_status": "complete", "evaluation": None}


# --- session/lifecycle_ops.py ---

WRAP_UP_EXIT_CODE = 10


def validate_policy_args(args: argparse.Namespace) -> tuple[ZoneInfo, dt.datetime]:
    tz = ZoneInfo(args.tz)
    now = resolve_now(args.now, tz)
    if args.mode in ("until", "hybrid") and not args.until:
        raise SystemExit("--until is required for modes 'until' and 'hybrid'")
    if args.mode in ("rounds", "hybrid") and args.rounds is None:
        raise SystemExit("--rounds is required for modes 'rounds' and 'hybrid'")
    if args.rounds is not None and args.rounds <= 0:
        raise SystemExit("--rounds must be a positive integer")
    if args.wave_size <= 0:
        raise SystemExit("--wave-size must be a positive integer")
    if args.buffer_minutes < 0:
        raise SystemExit("--buffer-minutes must be >= 0")
    if args.default_round_sec <= 0:
        raise SystemExit("--default-round-sec must be > 0")
    return tz, now


def build_initial_state(
    args: argparse.Namespace,
    state_path: str,
    *,
    allow_pending_config: bool = False,
) -> tuple[dict[str, Any], dt.datetime]:
    tz, now = validate_policy_args(args)
    config_path: str | None = None
    config_pending = False
    if args.config:
        if allow_pending_config and not os.path.isfile(args.config):
            config_path = os.path.relpath(os.path.abspath(args.config), os.path.dirname(os.path.abspath(state_path)))
            config_pending = True
        else:
            try:
                cfg = load_json(args.config)
            except (OSError, ValueError) as exc:
                raise SystemExit(f"Invalid or missing config at {args.config}: {exc}") from exc
            errors = validate_config_dict(cfg)
            if errors:
                raise SystemExit(f"Invalid config at {args.config}: {'; '.join(errors)}")
            config_path = os.path.relpath(os.path.abspath(args.config), os.path.dirname(os.path.abspath(state_path)))

    deadline_dt = parse_clock_or_iso(args.until, tz, now) if args.until else None
    cutoff_dt = (deadline_dt - dt.timedelta(minutes=args.buffer_minutes)) if deadline_dt else None
    state: dict[str, Any] = {
        "version": 2,
        "config_path": config_path,
        "config_pending": config_pending,
        "mode": args.mode,
        "timezone": args.tz,
        "created_at": now.isoformat(),
        "target_rounds": args.rounds,
        "wave_size": args.wave_size,
        "buffer_minutes": args.buffer_minutes if deadline_dt else 0,
        "default_round_sec": args.default_round_sec,
        "deadline": deadline_dt.isoformat() if deadline_dt else None,
        "cutoff": cutoff_dt.isoformat() if cutoff_dt else None,
        "waves": [],
        "rounds": [],
    }
    return state, now


def bootstrap_session_state(args: argparse.Namespace) -> dict[str, Any]:
    validate_policy_args(args)
    raw_src_paths = getattr(args, "source_path", None) or []
    src_paths = [raw_src_paths] if isinstance(raw_src_paths, str) else [str(p) for p in raw_src_paths if str(p).strip()]
    for sp in src_paths:
        if not sp.startswith(("http://", "https://")) and not os.path.exists(sp):
            raise SystemExit(f"Source artifact not found at {sp}")

    cfg: dict[str, Any] = {}
    allow_pending = bool(getattr(args, "allow_pending_config", False))
    if allow_pending and not os.path.isfile(args.config):
        if not args.product.strip() or not args.platform.strip():
            raise SystemExit("--allow-pending-config requires explicit --product and --platform flags.")
    else:
        try:
            cfg = load_json(args.config)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"Invalid or missing config at {args.config}: {exc}") from exc
        errors = validate_config_dict(cfg)
        if errors:
            raise SystemExit(f"Invalid config at {args.config}: {'; '.join(errors)}")

    product = args.product.strip() or str(cfg.get("app_name") or "")
    platform = args.platform.strip() or str(cfg.get("platform") or "")
    target_name = str(getattr(args, "target", None) or "").strip() or product
    project_path = os.path.abspath(str(getattr(args, "project_path", None) or os.getcwd()))
    target_devices = cfg.get("target_devices") or []
    default_device = str(target_devices[0]) if isinstance(target_devices, list) and target_devices else ""
    device = args.device.strip() or default_device

    manifest = allocate_session_and_run(
        runs_root=args.runs_root,
        task=args.task,
        product=product,
        platform=platform,
        tz_name=args.tz,
        device=device,
    )
    session_dir = os.path.abspath(manifest["session_dir"])
    session_id = str(manifest["session_id"])
    run_dir = os.path.abspath(manifest["run_dir"])
    state_path = os.path.join(session_dir, "state.json")

    try:
        state, now = build_initial_state(args, state_path, allow_pending_config=allow_pending)
        ensure_auto_refine_gitignore(state_path)

        exploration_map_path = os.path.join(session_dir, "exploration_map.json")
        init_exploration_map(exploration_map_path)
        defects_path = os.path.join(session_dir, "defects.json")
        init_defects_file(defects_path)

        brief_path = os.path.join(session_dir, "brief.json")
        src_kind = getattr(args, "source_kind", None) or ("prototype" if src_paths else "product")
        brief_obj = init_or_update_brief(
            brief_path,
            source_kind=src_kind,
            source_paths=src_paths if src_paths else None,
            self_reference=(False if src_paths else True),
            instructions=getattr(args, "instruction", None) or [],
            destination_name=product,
            project_path=project_path,
            destination_target=target_name,
            destination_platform=platform,
            destination_version=getattr(args, "target_version", None),
        )
        if src_paths:
            local_paths = [p for p in src_paths if not p.startswith(("http://", "https://"))]
            if local_paths:
                lock_meta = lock_source_artifact(
                    session_dir=session_dir,
                    source_path=local_paths,
                    kind=src_kind,
                    self_reference=False,
                )
                brief_obj["source"].update(
                    {
                        "locked_path": lock_meta["locked_path"],
                        "entry_path": lock_meta["entry_path"],
                        "sha256": lock_meta["sha256"],
                        "locked_at": lock_meta["locked_at"],
                    }
                )
                save_json(brief_path, brief_obj)

        baseline_path = resolve_baseline_path(project_path, target_name, platform)
        inc_scope = compute_incremental_scope(baseline_path, brief_obj)
        if inc_scope["has_baseline"] and not inc_scope["source_changed"] and not any(
            item.get("kind") == "behavior" for item in inc_scope["pending_items"]
        ):
            state["incremental_zero_behavior_delta"] = True
        save_json(state_path, state)

        baseline_ref = (
            os.path.relpath(baseline_path, project_path).replace(os.sep, "/")
            if os.path.isdir(project_path)
            else baseline_path
        )
        manifest_payload = write_session_manifest(session_dir, baseline_ref=baseline_ref)
    except Exception:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise

    write_active_session_pointer(state_path, now.isoformat())
    return {
        "session_id": session_id,
        "session_dir": session_dir,
        "run_dir": run_dir,
        "state_path": state_path,
        "manifest_path": os.path.join(session_dir, "manifest.json"),
        "manifest": manifest_payload,
        "config_path": os.path.abspath(args.config),
        "config_pending": allow_pending and not os.path.isfile(args.config),
        "exploration_map_path": exploration_map_path,
        "defects_path": defects_path,
        "brief_path": brief_path,
        "baseline_path": baseline_path,
        "incremental_scope": inc_scope,
        "evaluation": evaluate_state(state, args.now, for_wave=True, session_dir=session_dir),
    }


def _ensure_config_ready_for_mutation(state_path: str, state: dict[str, Any]) -> None:
    """Verify pending project config has been initialized before recording rounds or waves."""
    if not state.get("config_pending"):
        return
    resolved_cfg = resolve_config_path_for_status(state_path, state.get("config_path"))
    if resolved_cfg and os.path.isfile(resolved_cfg):
        try:
            cfg = load_json(resolved_cfg)
        except (OSError, ValueError) as exc:
            raise SessionIntegrityError(f"Invalid pending config at {resolved_cfg}: {exc}") from exc
        errors = validate_config_dict(cfg)
        if errors:
            raise SessionIntegrityError(f"Invalid pending config at {resolved_cfg}: {'; '.join(errors)}")
        state["config_pending"] = False
        return
    raise SessionIntegrityError(
        f"Project config is still pending at '{resolved_cfg or state.get('config_path')}'; "
        "run refine_controller.py init-config before starting or recording rounds or waves."
    )


def start_round_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    with locked_file(state_path):
        state = load_json(state_path)
        _ensure_config_ready_for_mutation(state_path, state)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        round_entry: dict[str, Any] = {"round_id": args.round_id, "wave": args.wave, "started_at": now.isoformat()}
        if getattr(args, "edge_id", None):
            round_entry["edge_id"] = str(args.edge_id).strip()
        if getattr(args, "run_dir", None):
            round_entry["run_dir"] = str(args.run_dir).strip()
        state.setdefault("active_rounds", {})[args.round_id] = round_entry
        save_json(state_path, state)
    return {"state_path": os.path.abspath(state_path), **round_entry}


def record_round_state(state_path: str, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    audited_frames = [f.strip() for f in args.audited_frames.split(",") if f.strip()]
    if getattr(args, "validate_audited_frames", False):
        state_dir = os.path.dirname(os.path.abspath(state_path))
        missing = [
            ref
            for ref in audited_frames
            if not any(os.path.isfile(c) for c in (ref, os.path.join(state_dir, ref), os.path.abspath(ref)))
        ]
        if missing:
            return (2, {"valid": False, "missing_audited_frames": missing})

    sdir = os.path.dirname(os.path.abspath(state_path))
    map_path = os.path.join(sdir, "exploration_map.json")

    with locked_file(state_path):
        state = load_json(state_path)
        _ensure_config_ready_for_mutation(state_path, state)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        rounds: list[dict[str, Any]] = state.setdefault("rounds", [])
        active_rounds = state.get("active_rounds")
        active_entry_peek = active_rounds.get(args.round_id) if isinstance(active_rounds, dict) else None

        existing_idx = next((idx for idx, r in enumerate(rounds) if r.get("round_id") == args.round_id), None)
        prev = rounds[existing_idx] if existing_idx is not None else {}

        resolved_eid = (
            str(args.edge_id).strip()
            if getattr(args, "edge_id", None) and str(args.edge_id).strip()
            else str((active_entry_peek or {}).get("edge_id") or prev.get("edge_id") or "").strip()
        )

        if resolved_eid and os.path.isfile(map_path):
            try:
                map_data = load_map(map_path)
            except (OSError, ValueError) as exc:
                raise SessionIntegrityError(f"Corrupted exploration_map.json at {map_path}: {exc}") from exc
            known_eids = {
                str(e.get("id") or "")
                for e in (map_data.get("edges") or [])
                if isinstance(e, dict) and e.get("id")
            }
            if resolved_eid not in known_eids:
                raise SessionIntegrityError(
                    f"Cannot record round '{args.round_id}': edge_id '{resolved_eid}' is not registered in {map_path}."
                )

        active_entry = active_rounds.pop(args.round_id, None) if isinstance(active_rounds, dict) else None
        resolved_dur = args.duration_sec
        if resolved_dur is None and isinstance(active_entry, dict) and active_entry.get("started_at"):
            try:
                elapsed = (now - parse_clock_or_iso(str(active_entry["started_at"]), tz, now)).total_seconds()
                if elapsed > 0.0:
                    resolved_dur = round(elapsed, 2)
            except ValueError:
                pass

        attempts = (int(prev.get("attempts") or 1) + 1) if existing_idx is not None else 1
        prev_total = prev.get("total_duration_sec") if prev.get("total_duration_sec") is not None else prev.get("duration_sec")
        total_dur = (
            (float(prev_total or 0.0) + float(resolved_dur))
            if (existing_idx is not None and resolved_dur is not None)
            else (float(resolved_dur) if resolved_dur is not None else (float(prev_total) if prev_total is not None else None))
        )

        resolved_rdir = (
            str(args.run_dir).strip()
            if getattr(args, "run_dir", None) and str(args.run_dir).strip()
            else str((active_entry or {}).get("run_dir") or prev.get("run_dir") or "").strip()
        )
        defect_ids = [d.strip() for d in str(getattr(args, "defect_ids", "") or "").split(",") if d.strip()]
        if not defect_ids and isinstance(prev.get("defect_ids"), list):
            defect_ids = [str(d).strip() for d in prev["defect_ids"] if str(d).strip()]

        entry: dict[str, Any] = {
            "round_id": args.round_id,
            "wave": args.wave,
            "status": args.status,
            "attempts": attempts,
            "duration_sec": resolved_dur,
            "total_duration_sec": total_dur,
            "audited_frames": audited_frames,
            "notes": args.notes,
            "recorded_at": now.isoformat(),
        }
        if resolved_eid:
            entry["edge_id"] = resolved_eid
        if resolved_rdir:
            entry["run_dir"] = resolved_rdir
        if defect_ids:
            entry["defect_ids"] = defect_ids

        if existing_idx is not None:
            rounds[existing_idx] = entry
        else:
            rounds.append(entry)
        save_json(state_path, state)
        write_session_manifest(sdir)

    return (0, evaluate_state(state, args.now, for_wave=True, session_dir=sdir))


def record_wave_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    sdir = os.path.dirname(os.path.abspath(state_path))
    with locked_file(state_path):
        state = load_json(state_path)
        _ensure_config_ready_for_mutation(state_path, state)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        waves: list[dict[str, Any]] = state.setdefault("waves", [])
        entry = {
            "wave": args.wave,
            "commit": args.commit,
            "rounds": [r.strip() for r in args.rounds.split(",") if r.strip()],
            "notes": args.notes,
            "banked_at": now.isoformat(),
        }
        for idx, existing in enumerate(waves):
            if existing.get("wave") == args.wave:
                waves[idx] = entry
                break
        else:
            waves.append(entry)
        save_json(state_path, state)
        write_session_manifest(sdir)
    return evaluate_state(state, args.now, for_wave=True, session_dir=sdir)


def extend_session_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    explicit_mode = getattr(args, "mode", None)
    if not args.until and args.hours is None and args.add_rounds is None and not explicit_mode:
        raise SystemExit("extend requires at least one of --until, --hours, --add-rounds, or --mode")

    with locked_file(state_path):
        state = load_json(state_path)
        prev_mode = str(state.get("mode") or "rounds")
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        stored_buf = state.get("buffer_minutes")
        buf_min = args.buffer_minutes if args.buffer_minutes is not None else (int(stored_buf) if stored_buf is not None else 20)
        if buf_min < 0:
            raise SystemExit("--buffer-minutes must be >= 0")

        if args.until or args.hours is not None:
            if explicit_mode == "rounds":
                raise SystemExit("Cannot pass --mode rounds while extending --until or --hours.")
            old_iso = state.get("deadline")
            old_utc = dt.datetime.fromisoformat(old_iso).astimezone(dt.timezone.utc) if old_iso else None
            if args.until:
                new_deadline = parse_clock_or_iso(args.until, tz, now)
                new_utc = new_deadline.astimezone(dt.timezone.utc)
                if old_utc is not None and new_utc < old_utc:
                    raise SystemExit(
                        f"Refusing to shrink existing deadline ({old_iso}) to earlier time ({new_deadline.isoformat()})."
                    )
            else:
                if float(args.hours) <= 0:
                    raise SystemExit("--hours must be > 0")
                now_utc = now.astimezone(dt.timezone.utc)
                base_utc = old_utc if (old_utc and old_utc >= now_utc) else now_utc
                new_utc = base_utc + dt.timedelta(seconds=round(float(args.hours) * 3600.0))
                new_deadline = new_utc.astimezone(tz)

            state["deadline"] = new_deadline.isoformat()
            state["cutoff"] = (new_utc - dt.timedelta(minutes=buf_min)).astimezone(tz).isoformat()
            state["buffer_minutes"] = buf_min
            if explicit_mode is None and state.get("mode") == "rounds":
                state["mode"] = "hybrid"

        if args.add_rounds is not None:
            if explicit_mode == "until":
                raise SystemExit("Cannot pass --mode until while extending --add-rounds.")
            if int(args.add_rounds) <= 0:
                raise SystemExit("--add-rounds must be a positive integer")
            passed_rounds = sum(1 for r in (state.get("rounds") or []) if r.get("status") == "pass")
            prev_target = state.get("target_rounds")
            base_rounds = max(int(prev_target), passed_rounds) if prev_target is not None else passed_rounds
            state["target_rounds"] = base_rounds + int(args.add_rounds)
            if explicit_mode is None and state.get("mode") == "until":
                state["mode"] = "hybrid"

        if explicit_mode is not None:
            if explicit_mode == "rounds":
                if state.get("target_rounds") is None:
                    raise SystemExit("--mode rounds requires target_rounds (pass --add-rounds).")
                state["deadline"] = None
                state["cutoff"] = None
                state["buffer_minutes"] = 0
            elif explicit_mode == "until":
                if not state.get("deadline"):
                    raise SystemExit("--mode until requires an active deadline (pass --until or --hours).")
                state["target_rounds"] = None
            elif explicit_mode == "hybrid":
                if state.get("target_rounds") is None or not state.get("deadline"):
                    raise SystemExit("--mode hybrid requires both target_rounds and an active deadline.")
            state["mode"] = explicit_mode

        mode_changed = state.get("mode") != prev_mode
        if mode_changed:
            state.setdefault("mode_transitions", []).append(
                {
                    "from_mode": prev_mode,
                    "to_mode": state["mode"],
                    "changed_at": now.isoformat(),
                }
            )

        save_json(state_path, state)
    ev = evaluate_state(state, args.now, for_wave=True, session_dir=os.path.dirname(os.path.abspath(state_path)))
    ev["previous_mode"] = prev_mode
    ev["mode_changed"] = mode_changed
    return ev
