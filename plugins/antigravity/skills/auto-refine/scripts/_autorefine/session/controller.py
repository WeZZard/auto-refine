"""Project config schema, pacing evaluation, and session lifecycle operations (Layer 3)."""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
from typing import Any
from zoneinfo import ZoneInfo

from _autorefine.common import (
    allocate_session_and_run, ensure_auto_refine_gitignore, load_json, locked_file,
    parse_clock_or_iso, resolve_now, save_json, slugify,
)
from _autorefine.ledger import init_defects_file, summarize_behaviors, summarize_defects
from _autorefine.map import init_exploration_map, load_map
from _autorefine.session.intake import (
    compute_incremental_scope, init_or_update_brief, lock_source_artifact, resolve_baseline_path, write_session_manifest,
)

WRAP_UP_EXIT_CODE = 10
REQUIRED_CONFIG_KEYS = ("app_name", "platform", "design_principles", "ui_test_command", "full_test_command")
OPTIONAL_STRING_KEYS = (
    "record_command", "hig_standard", "auditor_model", "auditor_reasoning_effort",
    "static_check_command", "deploy_command", "ledger_path",
)

class SessionIntegrityError(RuntimeError):
    """Raised when session ledgers, pointers, or capability gates fail closed."""

def _split_csv(raw: Any) -> list[str]:
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]

def _load_checked_json(path: str, label: str, loader: Any = load_json) -> dict[str, Any]:
    try:
        return loader(path)
    except (OSError, ValueError) as exc:
        raise SessionIntegrityError(f"Corrupted {label} at {path}: {exc}") from exc

def _load_valid_config(config_path: str, *, exc_cls: type[Exception] = SystemExit, prefix: str = "Invalid or missing config", invalid_prefix: str = "Invalid config") -> dict[str, Any]:
    try:
        cfg = load_json(config_path)
    except (OSError, ValueError) as exc:
        raise exc_cls(f"{prefix} at {config_path}: {exc}") from exc
    if errors := validate_config_dict(cfg):
        raise exc_cls(f"{invalid_prefix} at {config_path}: {'; '.join(errors)}")
    return cfg

def _state_tz_now(state: dict[str, Any], now_override: str | None) -> tuple[ZoneInfo, dt.datetime]:
    tz = ZoneInfo(state.get("timezone") or "UTC")
    return tz, resolve_now(now_override, tz)


def _parse_iso_utc(raw: str, tz: ZoneInfo) -> dt.datetime:
    """Parse an ISO-8601 timestamp (supporting trailing 'Z' and naive strings) into UTC."""
    parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    return (parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed).astimezone(dt.timezone.utc)

def _upsert_by_key(items: list[dict[str, Any]], key: str, value: Any, entry: dict[str, Any]) -> None:
    for idx, existing in enumerate(items):
        if existing.get(key) == value:
            items[idx] = entry
            return
    items.append(entry)

def _find_auto_refine_root(path: str) -> str | None:
    cur = os.path.abspath(path)
    while os.path.basename(cur) != ".auto-refine":
        if (parent := os.path.dirname(cur)) == cur:
            return None
        cur = parent
    return cur

def _iter_run_state_paths(auto_refine_root: str) -> list[str]:
    runs_dir = os.path.join(auto_refine_root, "runs")
    if not os.path.isdir(runs_dir):
        return []
    return [
        os.path.abspath(st) for entry in sorted(os.listdir(runs_dir))
        if not entry.startswith(".") and os.path.isfile(st := os.path.join(runs_dir, entry, "state.json"))
    ]

def _read_pointer_state_path(auto_refine_root: str, ptr_path: str, *, strict: bool = False) -> tuple[str | None, dict[str, Any] | None]:
    try:
        data = load_json(ptr_path)
    except (OSError, ValueError) as exc:
        if strict:
            raise SessionIntegrityError(f"Corrupted active_session.json at {ptr_path}: {exc}") from exc
        return (None, None)
    raw_sp = data.get("state_path") if isinstance(data, dict) else None
    if not isinstance(raw_sp, str) or not raw_sp.strip():
        if strict:
            raise SessionIntegrityError(f"Invalid active_session.json at {ptr_path}: missing 'state_path'.")
        return (None, data)
    return (os.path.abspath(raw_sp if os.path.isabs(raw_sp) else os.path.join(auto_refine_root, raw_sp)), data)

def write_active_session_pointer(state_path: str, now_iso: str, *, finalized: bool = False) -> str | None:
    """Record active session `state_path` in `<auto_refine_root>/active_session.json`."""
    if (auto_refine_root := _find_auto_refine_root(state_path)) is None:
        return None
    ptr_path = os.path.join(auto_refine_root, "active_session.json")
    save_json(ptr_path, {"state_path": os.path.abspath(state_path), "updated_at": now_iso, "finalized": bool(finalized)})
    return ptr_path

def _list_unfinalized_run_states(auto_refine_root: str) -> list[str]:
    active: list[str] = []
    for st_path in _iter_run_state_paths(auto_refine_root):
        try:
            st_data = load_json(st_path)
            if isinstance(st_data, dict) and not st_data.get("finalized_at"):
                active.append(st_path)
        except (OSError, ValueError):
            active.append(st_path)
    return active

def resolve_active_session_state_path(start_dir: str | None = None) -> str | None:
    """Walk upward from `start_dir` (default CWD) to locate a single unfinalized `.auto-refine` session `state.json`."""
    cur = os.path.abspath(start_dir or os.getcwd())
    while True:
        candidate_root = os.path.join(cur, ".auto-refine")
        if len(unfinalized := _list_unfinalized_run_states(candidate_root)) > 1:
            names = [os.path.basename(os.path.dirname(p)) for p in unfinalized]
            raise SessionIntegrityError(f"Multiple unfinalized sessions exist under '{os.path.join(candidate_root, 'runs')}' ({names}); pass --session-dir or --state explicitly.")
        if os.path.isfile(ptr_path := os.path.join(candidate_root, "active_session.json")):
            resolved, data = _read_pointer_state_path(candidate_root, ptr_path, strict=True)
            assert resolved is not None and data is not None
            if not os.path.isfile(resolved):
                raise SessionIntegrityError(f"Active session state file referenced by {ptr_path} does not exist: {resolved}")
            st_obj = _load_checked_json(resolved, "state.json")
            if bool(data.get("finalized")) or (isinstance(st_obj, dict) and st_obj.get("finalized_at")):
                raise SessionIntegrityError(f"Active session at '{os.path.dirname(resolved)}' is already finalized; bootstrap a new session or pass --session-dir explicitly.")
            return resolved
        if os.path.isfile(direct_state := os.path.join(candidate_root, "state.json")):
            if isinstance(direct_obj := _load_checked_json(direct_state, "state.json"), dict) and direct_obj.get("finalized_at"):
                raise SessionIntegrityError(f"Session at '{candidate_root}' is already finalized; pass --state explicitly.")
            return os.path.abspath(direct_state)
        if (parent := os.path.dirname(cur)) == cur:
            return None
        cur = parent

def resolve_config_path_for_status(state_path: str, stored_config_path: str | None) -> str | None:
    if not stored_config_path:
        return None
    return stored_config_path if os.path.isabs(stored_config_path) else os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(state_path)), stored_config_path)
    )

def clear_pending_config_for_sessions(config_path: str) -> list[str]:
    """Clear `config_pending` on any session `state.json` waiting on `config_path`."""
    cfg_abs = os.path.abspath(config_path)
    root = _find_auto_refine_root(cfg_abs)
    if root is None or not os.path.isdir(root):
        return []
    ptr_state = _read_pointer_state_path(root, ptr_p)[0] if os.path.isfile(ptr_p := os.path.join(root, "active_session.json")) else None
    candidates = list(dict.fromkeys(os.path.abspath(p) for p in [os.path.join(root, "state.json"), ptr_state or "", *_iter_run_state_paths(root)] if p and os.path.isfile(p)))
    cleared: list[str] = []
    for st_path in candidates:
        try:
            with locked_file(st_path):
                st_data = load_json(st_path)
                if isinstance(st_data, dict) and st_data.get("config_pending"):
                    if (rcfg := resolve_config_path_for_status(st_path, st_data.get("config_path"))) and os.path.abspath(rcfg) == cfg_abs:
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
        elif not isinstance(val, str) or not val.strip():
            errors.append(f"'{key}' must be a non-empty string")
    if "target_devices" in cfg and (devices := cfg["target_devices"]) is not None:
        if not isinstance(devices, list) or not all(isinstance(x, str) and x.strip() for x in devices):
            errors.append("'target_devices' must be a list of non-empty strings when provided")
    for key in OPTIONAL_STRING_KEYS:
        if key in cfg and (val := cfg[key]) is not None:
            if not isinstance(val, str):
                errors.append(f"'{key}' must be a string or null when provided")
            elif key in ("record_command", "auditor_model", "auditor_reasoning_effort") and not val.strip():
                errors.append(f"'{key}' must be a non-empty string or null")
    return errors

def init_config_payload(
    *, app_name: str, platform: str, target_devices: str, hig_standard: str, principles: list[str],
    auditor_model: str | None, auditor_reasoning_effort: str | None, record_command: str | None,
    ui_test_command: str, full_test_command: str, static_check_command: str | None,
    deploy_command: str | None, ledger_path: str | None, ledger_target: str | None,
) -> dict[str, Any]:
    return {
        "app_name": app_name, "platform": platform, "target_devices": _split_csv(target_devices),
        "hig_standard": hig_standard, "design_principles": [p for p in principles if p.strip()],
        "auditor_model": auditor_model.strip() if isinstance(auditor_model, str) and auditor_model.strip() else None,
        "auditor_reasoning_effort": auditor_reasoning_effort.strip() if isinstance(auditor_reasoning_effort, str) and auditor_reasoning_effort.strip() else None,
        "record_command": record_command, "ui_test_command": ui_test_command, "full_test_command": full_test_command,
        "static_check_command": static_check_command, "deploy_command": deploy_command,
        "ledger_path": ledger_path or (f"playtest-ledger-{slugify(ledger_target, 'target')}.md" if ledger_target else "playtest-ledger.md"),
    }

def compute_avg_round_sec(history: list[dict[str, Any]], default_sec: float, created_at_iso: str | None = None, tz: ZoneInfo | None = None) -> float:
    """Compute moving-average round duration from explicit durations or recorded timestamps."""
    durations = [
        float(raw) for entry in history
        if (raw := (entry.get("total_duration_sec") if entry.get("total_duration_sec") is not None else entry.get("duration_sec"))) is not None and float(raw) > 0
    ]
    if durations:
        return sum(recent := durations[-8:]) / len(recent)
    if history and created_at_iso:
        zone = tz or ZoneInfo("UTC")
        try:
            created_utc = _parse_iso_utc(str(created_at_iso), zone)
            if (recorded_utcs := [_parse_iso_utc(str(e["recorded_at"]), zone) for e in history if e.get("recorded_at")]):
                if (elapsed := (max(recorded_utcs) - created_utc).total_seconds()) > 0.0:
                    return elapsed / len(history)
        except ValueError:
            pass
    return default_sec

def inspect_session_artifacts(session_dir: str) -> dict[str, Any]:
    """Inspect `brief.json`, `behaviors.json`, `defects.json`, and `exploration_map.json` v2."""
    s_abs = os.path.abspath(session_dir)
    brief = _load_checked_json(p, "brief.json") if os.path.isfile(p := os.path.join(s_abs, "brief.json")) else None
    if isinstance(brief, dict) and isinstance(caps := brief.get("capabilities"), dict) and caps.get("ready") is False:
        raise SessionIntegrityError(f"Capture capability gate failed: {'; '.join(str(r) for r in (caps.get('reasons') or [])) or 'capability check failed'}")
    beh_summary = _load_checked_json(p, "behaviors.json", summarize_behaviors) if os.path.isfile(p := os.path.join(s_abs, "behaviors.json")) else None
    def_summary = _load_checked_json(p, "defects.json", summarize_defects) if os.path.isfile(p := os.path.join(s_abs, "defects.json")) else None
    map_data = _load_checked_json(p, "exploration_map.json", load_map) if os.path.isfile(p := os.path.join(s_abs, "exploration_map.json")) else None
    edges = [e for e in (map_data.get("edges") or []) if isinstance(e, dict)] if isinstance(map_data, dict) else None
    map_edge_summary = {
        "total": len(edges), "passed": sum(1 for e in edges if e.get("status") == "passed"),
        "pending_or_active": sum(1 for e in edges if e.get("status") in ("pending", "in_progress")),
    } if edges is not None else None
    source = (brief or {}).get("source") or {}
    is_paired = bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype")
    return {
        "brief": brief, "is_paired": is_paired, "beh_summary": beh_summary, "def_summary": def_summary,
        "has_source_tracking": bool(is_paired or (beh_summary and beh_summary.get("total", 0) > 0)),
        "map_edge_summary": map_edge_summary,
    }

def evaluate_state(state: dict[str, Any], now_override: str | None = None, for_wave: bool = False, session_dir: str | None = None) -> dict[str, Any]:
    """Single authoritative evaluator for stop policy, deadline buffer, capability gates, and behavior completion."""
    tz, now = _state_tz_now(state, now_override)
    now_utc = now.astimezone(dt.timezone.utc)
    mode, target_rounds, wave_size = state["mode"], state.get("target_rounds"), int(state.get("wave_size") or 5)
    history = state.get("rounds", [])
    passed_rounds = sum(1 for r in history if r.get("status") == "pass")
    avg_round_sec = compute_avg_round_sec(history, float(state.get("default_round_sec") or 180.0), created_at_iso=state.get("created_at"), tz=tz)
    deadline_iso, cutoff_iso = state.get("deadline"), state.get("cutoff")
    cutoff_utc = _parse_iso_utc(str(cutoff_iso), tz) if cutoff_iso else None
    seconds_to_cutoff = (cutoff_utc - now_utc).total_seconds() if cutoff_utc is not None else None
    estimated_additional = max(0, int(seconds_to_cutoff // max(30.0, avg_round_sec))) if seconds_to_cutoff is not None else None

    action, reason, recommended_wave_size = "continue", "within_budget", wave_size
    if mode == "rounds":
        assert target_rounds is not None
        if (remaining := max(0, int(target_rounds) - passed_rounds)) == 0:
            action, reason, recommended_wave_size = "wrap_up", f"target_rounds_reached ({passed_rounds}/{target_rounds})", 0
        else:
            recommended_wave_size = min(wave_size, remaining)
    elif mode in ("until", "hybrid"):
        assert seconds_to_cutoff is not None and (mode == "until" or target_rounds is not None)
        met_target = mode == "hybrid" and passed_rounds >= int(target_rounds)
        if seconds_to_cutoff <= 0 or seconds_to_cutoff < avg_round_sec:
            action, recommended_wave_size, expired = "wrap_up", 0, seconds_to_cutoff <= 0
            reason = (
                ("cutoff_reached" if expired else "insufficient_time_for_one_round") if mode == "until"
                else (f"target_rounds_and_cutoff_reached ({passed_rounds}/{target_rounds})" if expired else "target_rounds_met_insufficient_time_for_more") if met_target
                else (f"cutoff_reached_before_target ({passed_rounds}/{target_rounds})" if expired else f"insufficient_time_before_target ({passed_rounds}/{target_rounds})")
            )
        else:
            cap = max(1, estimated_additional or 1)
            if mode == "hybrid" and met_target:
                reason = "extending_until_cutoff"
            recommended_wave_size = min(wave_size, cap) if (mode == "until" or met_target) else min(wave_size, int(target_rounds) - passed_rounds, cap)
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    completion_extra: dict[str, Any] = {}
    if session_dir:
        artifacts = inspect_session_artifacts(session_dir)
        beh, df, is_paired = artifacts["beh_summary"], artifacts["def_summary"], artifacts["is_paired"]
        allow_zero, open_defects = bool(state.get("incremental_zero_behavior_delta")), int((df or {}).get("open_count") or 0)
        if artifacts["has_source_tracking"]:
            tot, impl, rem = (int(beh["total"]), int(beh["implemented_count"]), int(beh["remaining_count"])) if beh else (0, 0, 0)
            beh_ready = allow_zero if (is_paired and tot == 0) else (bool(beh and beh["all_implemented"]) if tot > 0 else True)
            if beh_ready and open_defects == 0:
                completion_status = "complete" if action == "wrap_up" else "in_progress"
            elif action == "wrap_up" and mode == "rounds":
                action, completion_status = "continue", "in_progress"
                reason = "behaviors_not_recorded_yet" if (is_paired and tot == 0 and not allow_zero) else (
                    f"behaviors_incomplete ({impl}/{tot} implemented)" if not beh_ready else f"open_defects_remaining ({open_defects})"
                )
                recommended_wave_size = min(wave_size, max(1, rem or open_defects or 1))
            else:
                completion_status = "incomplete" if action == "wrap_up" else "in_progress"
            completion_extra = {
                "completion_status": completion_status, "behaviors_implemented": impl, "behaviors_total": tot,
                "behaviors_remaining": rem, "open_defects": open_defects,
                **({"missing_behaviors": beh["missing_behaviors"]} if (beh and not beh_ready and completion_status == "incomplete") else {}),
            }
        elif open_defects > 0:
            completion_extra["open_defects"] = open_defects

    if not for_wave and action == "continue":
        recommended_wave_size = 1
    return {
        "action": action, "reason": reason, "mode": mode, "timezone": str(tz), "now": now.isoformat(),
        "deadline": deadline_iso, "cutoff": cutoff_iso, "passed_rounds": passed_rounds, "target_rounds": target_rounds,
        "banked_waves": len(state.get("waves", [])),
        "seconds_to_cutoff": round(seconds_to_cutoff, 1) if seconds_to_cutoff is not None else None,
        "avg_round_sec": round(avg_round_sec, 1), "estimated_additional_rounds": estimated_additional,
        "recommended_wave_size": recommended_wave_size, **completion_extra,
    }

def evaluate_session_completion(session_dir: str, now_override: str | None = None) -> dict[str, Any]:
    """Evaluate session completion status for report rendering and finalizers."""
    s_abs = os.path.abspath(session_dir)
    if os.path.isfile(state_path := os.path.join(s_abs, "state.json")):
        ev = evaluate_state(load_json(state_path), now_override=now_override, for_wave=True, session_dir=s_abs)
        return {"completion_status": ev.get("completion_status") or ("complete" if ev["action"] == "wrap_up" else "in_progress"), "evaluation": ev}
    artifacts = inspect_session_artifacts(s_abs)
    beh, df = artifacts["beh_summary"], artifacts["def_summary"]
    if artifacts["is_paired"] and (not beh or beh.get("total", 0) == 0):
        return {"completion_status": "in_progress", "evaluation": None}
    if (beh and not beh["all_implemented"]) or (df and int(df.get("open_count") or 0) > 0):
        return {"completion_status": "incomplete", "evaluation": None}
    return {"completion_status": "complete", "evaluation": None}

def validate_policy_args(args: argparse.Namespace) -> tuple[ZoneInfo, dt.datetime]:
    tz = ZoneInfo(args.tz)
    now = resolve_now(args.now, tz)
    for bad, msg in (
        (args.mode in ("until", "hybrid") and not args.until, "--until is required for modes 'until' and 'hybrid'"),
        (args.mode in ("rounds", "hybrid") and args.rounds is None, "--rounds is required for modes 'rounds' and 'hybrid'"),
        (args.rounds is not None and args.rounds <= 0, "--rounds must be a positive integer"),
        (args.wave_size <= 0, "--wave-size must be a positive integer"),
        (args.buffer_minutes < 0, "--buffer-minutes must be >= 0"),
        (args.default_round_sec <= 0, "--default-round-sec must be > 0"),
    ):
        if bad:
            raise SystemExit(msg)
    return tz, now

def build_initial_state(args: argparse.Namespace, state_path: str, *, allow_pending_config: bool = False) -> tuple[dict[str, Any], dt.datetime]:
    tz, now = validate_policy_args(args)
    config_pending = bool(args.config and allow_pending_config and not os.path.isfile(args.config))
    if args.config and not config_pending:
        _load_valid_config(args.config)
    config_path = os.path.relpath(os.path.abspath(args.config), os.path.dirname(os.path.abspath(state_path))) if args.config else None
    deadline_utc = parse_clock_or_iso(args.until, tz, now).astimezone(dt.timezone.utc) if args.until else None
    cutoff_utc = (deadline_utc - dt.timedelta(minutes=args.buffer_minutes)) if deadline_utc is not None else None
    deadline_dt = deadline_utc.astimezone(tz) if deadline_utc is not None else None
    cutoff_dt = cutoff_utc.astimezone(tz) if cutoff_utc is not None else None
    return {
        "version": 2, "config_path": config_path, "config_pending": config_pending, "mode": args.mode,
        "timezone": args.tz, "created_at": now.isoformat(), "target_rounds": args.rounds, "wave_size": args.wave_size,
        "buffer_minutes": args.buffer_minutes if deadline_dt else 0, "default_round_sec": args.default_round_sec,
        "deadline": deadline_dt.isoformat() if deadline_dt else None,
        "cutoff": cutoff_dt.isoformat() if cutoff_dt else None, "waves": [], "rounds": [],
    }, now

def bootstrap_session_state(args: argparse.Namespace) -> dict[str, Any]:
    validate_policy_args(args)
    raw_src = getattr(args, "source_path", None) or []
    src_paths = [raw_src] if isinstance(raw_src, str) else [str(p) for p in raw_src if str(p).strip()]
    if missing_src := next((sp for sp in src_paths if not sp.startswith(("http://", "https://")) and not os.path.exists(sp)), None):
        raise SystemExit(f"Source artifact not found at {missing_src}")

    cfg: dict[str, Any] = {}
    allow_pending = bool(getattr(args, "allow_pending_config", False))
    if allow_pending and not os.path.isfile(args.config):
        if not args.product.strip() or not args.platform.strip():
            raise SystemExit("--allow-pending-config requires explicit --product and --platform flags.")
    else:
        cfg = _load_valid_config(args.config)

    product, platform = args.product.strip() or str(cfg.get("app_name") or ""), args.platform.strip() or str(cfg.get("platform") or "")
    target_name = str(getattr(args, "target", None) or "").strip() or product
    project_path = os.path.abspath(str(getattr(args, "project_path", None) or os.getcwd()))
    devices = cfg.get("target_devices") or []
    device = args.device.strip() or (str(devices[0]) if isinstance(devices, list) and devices else "")
    manifest = allocate_session_and_run(runs_root=args.runs_root, task=args.task, product=product, platform=platform, tz_name=args.tz, device=device)
    session_dir = os.path.abspath(manifest["session_dir"])
    state_path = os.path.join(session_dir, "state.json")
    try:
        state, now = build_initial_state(args, state_path, allow_pending_config=allow_pending)
        ensure_auto_refine_gitignore(state_path)
        map_path, defects_path, brief_path = (os.path.join(session_dir, fn) for fn in ("exploration_map.json", "defects.json", "brief.json"))
        init_exploration_map(map_path)
        init_defects_file(defects_path)
        src_kind = getattr(args, "source_kind", None) or ("prototype" if src_paths else "product")
        brief_obj = init_or_update_brief(
            brief_path, source_kind=src_kind, source_paths=src_paths or None, self_reference=not src_paths,
            instructions=getattr(args, "instruction", None) or [], destination_name=product, project_path=project_path,
            destination_target=target_name, destination_platform=platform, destination_version=getattr(args, "target_version", None),
        )
        if local_paths := [p for p in src_paths if not p.startswith(("http://", "https://"))]:
            lock_meta = lock_source_artifact(session_dir=session_dir, source_path=local_paths, kind=src_kind, self_reference=False)
            brief_obj["source"].update({k: lock_meta[k] for k in ("locked_path", "entry_path", "sha256", "locked_at")})
            save_json(brief_path, brief_obj)
        baseline_path = resolve_baseline_path(project_path, target_name, platform)
        inc_scope = compute_incremental_scope(baseline_path, brief_obj)
        if inc_scope["has_baseline"] and not inc_scope["source_changed"] and not any(i.get("kind") == "behavior" for i in inc_scope["pending_items"]):
            state["incremental_zero_behavior_delta"] = True
        save_json(state_path, state)
        baseline_ref = os.path.relpath(baseline_path, project_path).replace(os.sep, "/") if os.path.isdir(project_path) else baseline_path
        manifest_payload = write_session_manifest(session_dir, baseline_ref=baseline_ref)
    except Exception:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise
    write_active_session_pointer(state_path, now.isoformat())
    return {
        "session_id": str(manifest["session_id"]), "session_dir": session_dir, "run_dir": os.path.abspath(manifest["run_dir"]),
        "state_path": state_path, "manifest_path": os.path.join(session_dir, "manifest.json"), "manifest": manifest_payload,
        "config_path": os.path.abspath(args.config), "config_pending": allow_pending and not os.path.isfile(args.config),
        "exploration_map_path": map_path, "defects_path": defects_path, "brief_path": brief_path,
        "baseline_path": baseline_path, "incremental_scope": inc_scope,
        "evaluation": evaluate_state(state, args.now, for_wave=True, session_dir=session_dir),
    }

def _ensure_config_ready_for_mutation(state_path: str, state: dict[str, Any]) -> None:
    if not state.get("config_pending"):
        return
    if (rcfg := resolve_config_path_for_status(state_path, state.get("config_path"))) and os.path.isfile(rcfg):
        _load_valid_config(rcfg, exc_cls=SessionIntegrityError, prefix="Invalid pending config", invalid_prefix="Invalid pending config")
        state["config_pending"] = False
        return
    raise SessionIntegrityError(
        f"Project config is still pending at '{rcfg or state.get('config_path')}'; run refine_controller.py init-config before starting or recording rounds or waves."
    )

def start_round_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    with locked_file(state_path):
        state = load_json(state_path)
        _ensure_config_ready_for_mutation(state_path, state)
        _, now = _state_tz_now(state, args.now)
        round_entry: dict[str, Any] = {
            "round_id": args.round_id,
            "wave": args.wave,
            "started_at": now.isoformat(),
            **{
                k: stripped
                for k in ("edge_id", "run_dir")
                if (v := getattr(args, k, None)) is not None and (stripped := str(v).strip())
            },
        }
        state.setdefault("active_rounds", {})[args.round_id] = round_entry
        save_json(state_path, state)
    return {"state_path": os.path.abspath(state_path), **round_entry}

def record_round_state(state_path: str, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    audited_frames, sdir = _split_csv(args.audited_frames), os.path.dirname(os.path.abspath(state_path))
    if getattr(args, "validate_audited_frames", False):
        if missing := [r for r in audited_frames if not any(os.path.isfile(c) for c in (r, os.path.join(sdir, r), os.path.abspath(r)))]:
            return (2, {"valid": False, "missing_audited_frames": missing})

    map_path = os.path.join(sdir, "exploration_map.json")
    with locked_file(state_path):
        state = load_json(state_path)
        _ensure_config_ready_for_mutation(state_path, state)
        tz, now = _state_tz_now(state, args.now)
        rounds: list[dict[str, Any]] = state.setdefault("rounds", [])
        active_rounds = state.get("active_rounds")
        active_peek = active_rounds.get(args.round_id) if isinstance(active_rounds, dict) else None
        prev = next((r for r in rounds if r.get("round_id") == args.round_id), None) or {}
        pick = lambda field: str(val).strip() if ((val := getattr(args, field, None)) and str(val).strip()) else str((active_peek or {}).get(field) or prev.get(field) or "").strip()

        if (resolved_eid := pick("edge_id")) and os.path.isfile(map_path):
            map_data = _load_checked_json(map_path, "exploration_map.json", load_map)
            if resolved_eid not in {str(e.get("id") or "") for e in (map_data.get("edges") or []) if isinstance(e, dict) and e.get("id")}:
                raise SessionIntegrityError(f"Cannot record round '{args.round_id}': edge_id '{resolved_eid}' is not registered in {map_path}.")

        active_entry = active_rounds.pop(args.round_id, None) if isinstance(active_rounds, dict) else None
        resolved_dur = args.duration_sec
        if resolved_dur is None and isinstance(active_entry, dict) and active_entry.get("started_at"):
            try:
                started_utc = _parse_iso_utc(str(active_entry["started_at"]), tz)
                now_utc = now.astimezone(dt.timezone.utc)
                if (elapsed := (now_utc - started_utc).total_seconds()) > 0.0:
                    resolved_dur = round(elapsed, 2)
            except ValueError:
                pass
        attempts = (int(prev.get("attempts") or 1) + 1) if prev else 1
        prev_total = prev.get("total_duration_sec") if prev.get("total_duration_sec") is not None else prev.get("duration_sec")
        total_dur = (float(prev_total or 0.0) + float(resolved_dur)) if (prev and resolved_dur is not None) else (
            float(resolved_dur) if resolved_dur is not None else (float(prev_total) if prev_total is not None else None)
        )
        defect_ids = _split_csv(getattr(args, "defect_ids", "")) or (
            [str(d).strip() for d in prev["defect_ids"] if str(d).strip()] if isinstance(prev.get("defect_ids"), list) else []
        )
        entry: dict[str, Any] = {
            "round_id": args.round_id, "wave": args.wave, "status": args.status, "attempts": attempts,
            "duration_sec": resolved_dur, "total_duration_sec": total_dur,
            "audited_frames": audited_frames, "notes": args.notes, "recorded_at": now.isoformat(),
            **({"edge_id": resolved_eid} if resolved_eid else {}),
            **({"run_dir": rdir} if (rdir := pick("run_dir")) else {}),
            **({"defect_ids": defect_ids} if defect_ids else {}),
        }
        _upsert_by_key(rounds, "round_id", args.round_id, entry)
        save_json(state_path, state)
        write_session_manifest(sdir)
    return (0, evaluate_state(state, args.now, for_wave=True, session_dir=sdir))

def record_wave_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    sdir = os.path.dirname(os.path.abspath(state_path))
    with locked_file(state_path):
        state = load_json(state_path)
        _ensure_config_ready_for_mutation(state_path, state)
        _, now = _state_tz_now(state, args.now)
        _upsert_by_key(state.setdefault("waves", []), "wave", args.wave, {
            "wave": args.wave, "commit": args.commit, "rounds": _split_csv(args.rounds), "notes": args.notes, "banked_at": now.isoformat(),
        })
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
        tz, now = _state_tz_now(state, args.now)
        stored_buf = state.get("buffer_minutes")
        buf_min = args.buffer_minutes if args.buffer_minutes is not None else (int(stored_buf) if stored_buf is not None else 20)
        if buf_min < 0:
            raise SystemExit("--buffer-minutes must be >= 0")

        if args.until or args.hours is not None:
            if explicit_mode == "rounds":
                raise SystemExit("Cannot pass --mode rounds while extending --until or --hours.")
            old_iso = state.get("deadline")
            old_utc = _parse_iso_utc(str(old_iso), tz) if old_iso else None
            if args.until:
                new_utc = parse_clock_or_iso(args.until, tz, now).astimezone(dt.timezone.utc)
                new_deadline = new_utc.astimezone(tz)
                if old_utc is not None and new_utc < old_utc:
                    raise SystemExit(f"Refusing to shrink existing deadline ({old_iso}) to earlier time ({new_deadline.isoformat()}).")
            else:
                if float(args.hours) <= 0:
                    raise SystemExit("--hours must be > 0")
                now_utc = now.astimezone(dt.timezone.utc)
                new_utc = (old_utc if (old_utc and old_utc >= now_utc) else now_utc) + dt.timedelta(seconds=round(float(args.hours) * 3600.0))
                new_deadline = new_utc.astimezone(tz)
            state["deadline"], state["cutoff"], state["buffer_minutes"] = (
                new_deadline.isoformat(), (new_utc - dt.timedelta(minutes=buf_min)).astimezone(tz).isoformat(), buf_min
            )
            if explicit_mode is None and state.get("mode") == "rounds":
                state["mode"] = "hybrid"

        if args.add_rounds is not None:
            if explicit_mode == "until":
                raise SystemExit("Cannot pass --mode until while extending --add-rounds.")
            if int(args.add_rounds) <= 0:
                raise SystemExit("--add-rounds must be a positive integer")
            passed = sum(1 for r in (state.get("rounds") or []) if r.get("status") == "pass")
            prev_target = state.get("target_rounds")
            state["target_rounds"] = (max(int(prev_target), passed) if prev_target is not None else passed) + int(args.add_rounds)
            if explicit_mode is None and state.get("mode") == "until":
                state["mode"] = "hybrid"

        if explicit_mode is not None:
            if explicit_mode == "rounds" and state.get("target_rounds") is None:
                raise SystemExit("--mode rounds requires target_rounds (pass --add-rounds).")
            if explicit_mode == "until" and not state.get("deadline"):
                raise SystemExit("--mode until requires an active deadline (pass --until or --hours).")
            if explicit_mode == "hybrid" and (state.get("target_rounds") is None or not state.get("deadline")):
                raise SystemExit("--mode hybrid requires both target_rounds and an active deadline.")
            if explicit_mode == "rounds":
                state["deadline"], state["cutoff"], state["buffer_minutes"] = None, None, 0
            elif explicit_mode == "until":
                state["target_rounds"] = None
            state["mode"] = explicit_mode

        if mode_changed := (state.get("mode") != prev_mode):
            state.setdefault("mode_transitions", []).append({"from_mode": prev_mode, "to_mode": state["mode"], "changed_at": now.isoformat()})
        save_json(state_path, state)

    ev = evaluate_state(state, args.now, for_wave=True, session_dir=os.path.dirname(os.path.abspath(state_path)))
    ev["previous_mode"], ev["mode_changed"] = prev_mode, mode_changed
    return ev
