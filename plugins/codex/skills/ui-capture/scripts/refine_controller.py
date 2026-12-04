#!/usr/bin/env python3
"""
Project configuration, stop-condition, wave-pacing, and checkpoint controller
for auto-refine runs.

Subcommands:
  - init-config:     Write `.auto-refine/config.json` from CLI flags.
  - validate-config: Validate required fields and schema of `.auto-refine/config.json`.
  - init:            Initialize `.auto-refine/state.json` with stop policy & optional config ref.
  - record-round:    Record a round result, duration, wave index, and audited frame paths.
  - record-wave:     Record a banked wave checkpoint with commit SHA and included round IDs.
  - check:           Evaluate stop/pacing rules (exit 0 to continue, exit 10 to wrap up).
  - status:          Emit full state, config summary, waves, and round history as JSON.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

WRAP_UP_EXIT_CODE = 10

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


def parse_clock_or_iso(spec: str, tz: ZoneInfo, now: dt.datetime) -> dt.datetime:
    """Parse an HH:MM clock string or ISO-8601 datetime into an aware datetime."""
    raw = spec.strip()
    if len(raw) in (4, 5) and ":" in raw and "T" not in raw and "-" not in raw:
        hour_s, min_s = raw.split(":", 1)
        hour, minute = int(hour_s), int(min_s)
        local_now = now.astimezone(tz)
        candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= local_now:
            candidate += dt.timedelta(days=1)
        return candidate

    normalized = raw.replace("Z", "+00:00")
    parsed = dt.datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def resolve_now(now_override: str | None, tz: ZoneInfo) -> dt.datetime:
    """Resolve current time in `tz`, honoring optional test override."""
    if now_override:
        return parse_clock_or_iso(now_override, tz, dt.datetime.now(tz))
    return dt.datetime.now(tz)


def load_json(path: str) -> dict[str, Any]:
    """Load a UTF-8 JSON object from disk."""
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically persist a JSON payload to disk."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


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
    """
    Locate the `.auto-refine` root directory for `path` and create
    `<auto_refine_root>/.gitignore` containing `*\\n` only if it does not
    already exist (never overwriting a custom `.gitignore`).
    """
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
    save_json(
        ptr_path,
        {
            "state_path": os.path.abspath(state_path),
            "updated_at": now_iso,
        },
    )
    return ptr_path


def resolve_active_session_state_path(start_dir: str | None = None) -> str | None:
    """Walk upward from `start_dir` (default CWD) to find an active `.auto-refine` session state file."""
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
                resolved = raw_sp if os.path.isabs(raw_sp) else os.path.join(candidate_root, raw_sp)
                resolved = os.path.abspath(resolved)
                if os.path.isfile(resolved):
                    return resolved
        direct_state = os.path.join(candidate_root, "state.json")
        if os.path.isfile(direct_state):
            return os.path.abspath(direct_state)
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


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
            elif key == "record_command" and not val.strip():
                errors.append("'record_command' must be a non-empty string or null")

    return errors


def _resolve_state_path(args: argparse.Namespace) -> str:
    """Resolve state JSON path from `--state`/`--state-file`, `--session-dir`, or active session pointer."""
    state = getattr(args, "state", None)
    if state:
        return str(state)
    session_dir = getattr(args, "session_dir", None)
    if session_dir:
        return os.path.join(str(session_dir), "state.json")
    active = resolve_active_session_state_path()
    if active:
        return active
    raise SystemExit("Either --state/--state-file, --session-dir, or an active .auto-refine session must be present")


def _slugify_ledger_target(raw: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", raw.strip().lower()).strip("-")
    return cleaned or "target"


def compute_avg_round_sec(
    history: list[dict[str, Any]],
    default_sec: float,
    created_at_iso: str | None = None,
    tz: ZoneInfo | None = None,
) -> float:
    """
    Compute moving average round duration from explicit durations, or fall back
    to `(latest recorded_at - session created_at) / len(history)` when rounds were
    logged without `--duration-sec`.
    """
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
            recorded_dts: list[dt.datetime] = []
            for entry in history:
                rec_iso = entry.get("recorded_at")
                if rec_iso:
                    recorded_dts.append(parse_clock_or_iso(str(rec_iso), zone, created_dt))
            if recorded_dts:
                elapsed = (max(recorded_dts) - created_dt).total_seconds()
                if elapsed > 0.0:
                    return elapsed / len(history)
        except ValueError:
            pass

    return default_sec


def evaluate_state(
    state: dict[str, Any], now_override: str | None = None, for_wave: bool = False
) -> dict[str, Any]:
    """Evaluate stop policy, deadline buffer, and wave pacing against current state."""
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
            action = "wrap_up"
            reason = f"target_rounds_reached ({passed_rounds}/{target_rounds})"
            recommended_wave_size = 0
        else:
            recommended_wave_size = min(wave_size, remaining)
    elif mode == "until":
        assert seconds_to_cutoff is not None
        if seconds_to_cutoff <= 0:
            action = "wrap_up"
            reason = "cutoff_reached"
            recommended_wave_size = 0
        elif seconds_to_cutoff < avg_round_sec:
            action = "wrap_up"
            reason = "insufficient_time_for_one_round"
            recommended_wave_size = 0
        else:
            recommended_wave_size = min(wave_size, max(1, estimated_additional or 1))
    elif mode == "hybrid":
        assert target_rounds is not None and seconds_to_cutoff is not None
        if passed_rounds >= int(target_rounds):
            if seconds_to_cutoff <= 0:
                action = "wrap_up"
                reason = f"target_rounds_and_cutoff_reached ({passed_rounds}/{target_rounds})"
                recommended_wave_size = 0
            elif seconds_to_cutoff < avg_round_sec:
                action = "wrap_up"
                reason = "target_rounds_met_insufficient_time_for_more"
                recommended_wave_size = 0
            else:
                reason = "extending_until_cutoff"
                recommended_wave_size = min(wave_size, max(1, estimated_additional or 1))
        elif seconds_to_cutoff <= 0:
            action = "wrap_up"
            reason = f"cutoff_reached_before_target ({passed_rounds}/{target_rounds})"
            recommended_wave_size = 0
        elif seconds_to_cutoff < avg_round_sec:
            action = "wrap_up"
            reason = f"insufficient_time_before_target ({passed_rounds}/{target_rounds})"
            recommended_wave_size = 0
        else:
            remaining = int(target_rounds) - passed_rounds
            affordable = max(1, int(seconds_to_cutoff // max(30.0, avg_round_sec)))
            recommended_wave_size = min(wave_size, remaining, affordable)
    else:
        raise ValueError(f"Unsupported mode: {mode}")

    if not for_wave and action == "continue":
        recommended_wave_size = 1

    return {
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


def _resolve_config_path_for_status(state_path: str, stored_config_path: str | None) -> str | None:
    if not stored_config_path:
        return None
    if os.path.isabs(stored_config_path):
        return stored_config_path
    state_dir = os.path.dirname(os.path.abspath(state_path))
    return os.path.normpath(os.path.join(state_dir, stored_config_path))


def cmd_init_config(args: argparse.Namespace) -> int:
    if args.ledger_path:
        ledger_path = args.ledger_path
    elif args.ledger_target:
        ledger_path = f"playtest-ledger-{_slugify_ledger_target(args.ledger_target)}.md"
    else:
        ledger_path = "playtest-ledger.md"

    cfg: dict[str, Any] = {
        "app_name": args.app_name,
        "platform": args.platform,
        "target_devices": [x.strip() for x in args.target_devices.split(",") if x.strip()],
        "hig_standard": args.hig_standard,
        "design_principles": [p for p in args.principle if p.strip()],
        "auditor_model": args.auditor_model,
        "auditor_reasoning_effort": args.auditor_reasoning_effort,
        "record_command": args.record_command,
        "ui_test_command": args.ui_test_command,
        "full_test_command": args.full_test_command,
        "static_check_command": args.static_check_command,
        "deploy_command": args.deploy_command,
        "ledger_path": ledger_path,
    }
    errors = validate_config_dict(cfg)
    if errors:
        print(json.dumps({"valid": False, "errors": errors}, indent=2), file=sys.stderr)
        return 1
    save_json(args.config, cfg)
    ensure_auto_refine_gitignore(args.config)
    print(json.dumps({"valid": True, "config": os.path.abspath(args.config), **cfg}, indent=2))
    return 0


def cmd_validate_config(args: argparse.Namespace) -> int:
    cfg = load_json(args.config)
    errors = validate_config_dict(cfg)
    payload = {"valid": not errors, "errors": errors, "config": os.path.abspath(args.config)}
    print(json.dumps(payload, indent=2))
    return 0 if not errors else 1


def cmd_init(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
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

    config_path: str | None = None
    if args.config:
        cfg = load_json(args.config)
        errors = validate_config_dict(cfg)
        if errors:
            raise SystemExit(f"Invalid config at {args.config}: {'; '.join(errors)}")
        state_dir = os.path.dirname(os.path.abspath(state_path))
        config_path = os.path.relpath(os.path.abspath(args.config), state_dir)

    deadline_dt = parse_clock_or_iso(args.until, tz, now) if args.until else None
    cutoff_dt = (deadline_dt - dt.timedelta(minutes=args.buffer_minutes)) if deadline_dt else None

    state: dict[str, Any] = {
        "version": 2,
        "config_path": config_path,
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
    save_json(state_path, state)
    ensure_auto_refine_gitignore(state_path)
    write_active_session_pointer(state_path, now.isoformat())
    print(json.dumps(evaluate_state(state, args.now, for_wave=True), indent=2))
    return 0


def cmd_start_round(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    tz = ZoneInfo(state.get("timezone") or "UTC")
    now = resolve_now(args.now, tz)
    active_rounds: dict[str, Any] = state.setdefault("active_rounds", {})
    round_entry = {
        "round_id": args.round_id,
        "wave": args.wave,
        "started_at": now.isoformat(),
    }
    active_rounds[args.round_id] = round_entry
    save_json(state_path, state)
    print(json.dumps({"state_path": os.path.abspath(state_path), **round_entry}, indent=2))
    return 0


def cmd_record_round(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    tz = ZoneInfo(state.get("timezone") or "UTC")
    now = resolve_now(args.now, tz)
    rounds: list[dict[str, Any]] = state.setdefault("rounds", [])
    audited_frames = [f.strip() for f in args.audited_frames.split(",") if f.strip()]

    if getattr(args, "validate_audited_frames", False):
        state_dir = os.path.dirname(os.path.abspath(state_path))
        missing_frames: list[str] = []
        for frame_ref in audited_frames:
            candidates = (frame_ref, os.path.join(state_dir, frame_ref), os.path.abspath(frame_ref))
            if not any(os.path.isfile(cand) for cand in candidates):
                missing_frames.append(frame_ref)
        if missing_frames:
            print(json.dumps({"valid": False, "missing_audited_frames": missing_frames}, indent=2), file=sys.stderr)
            return 2

    active_rounds = state.get("active_rounds")
    active_entry = active_rounds.pop(args.round_id, None) if isinstance(active_rounds, dict) else None
    resolved_duration_sec: float | None = args.duration_sec
    if resolved_duration_sec is None and isinstance(active_entry, dict) and active_entry.get("started_at"):
        try:
            started_dt = parse_clock_or_iso(str(active_entry["started_at"]), tz, now)
            elapsed = (now - started_dt).total_seconds()
            if elapsed > 0.0:
                resolved_duration_sec = round(elapsed, 2)
        except ValueError:
            pass

    existing_idx: int | None = None
    for idx, existing in enumerate(rounds):
        if existing.get("round_id") == args.round_id:
            existing_idx = idx
            break

    if existing_idx is not None:
        prev = rounds[existing_idx]
        attempts = int(prev.get("attempts") or 1) + 1
        prev_total = prev.get("total_duration_sec")
        if prev_total is None:
            prev_total = prev.get("duration_sec")
        if resolved_duration_sec is not None:
            total_duration_sec: float | None = float(prev_total or 0.0) + float(resolved_duration_sec)
        else:
            total_duration_sec = float(prev_total) if prev_total is not None else None
    else:
        attempts = 1
        total_duration_sec = float(resolved_duration_sec) if resolved_duration_sec is not None else None

    entry = {
        "round_id": args.round_id,
        "wave": args.wave,
        "status": args.status,
        "attempts": attempts,
        "duration_sec": resolved_duration_sec,
        "total_duration_sec": total_duration_sec,
        "audited_frames": audited_frames,
        "notes": args.notes,
        "recorded_at": now.isoformat(),
    }
    if existing_idx is not None:
        rounds[existing_idx] = entry
    else:
        rounds.append(entry)

    save_json(state_path, state)
    print(json.dumps(evaluate_state(state, args.now, for_wave=True), indent=2))
    return 0


def cmd_record_wave(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    tz = ZoneInfo(state.get("timezone") or "UTC")
    now = resolve_now(args.now, tz)
    waves: list[dict[str, Any]] = state.setdefault("waves", [])
    round_ids = [r.strip() for r in args.rounds.split(",") if r.strip()]
    entry = {
        "wave": args.wave,
        "commit": args.commit,
        "rounds": round_ids,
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
    print(json.dumps(evaluate_state(state, args.now, for_wave=True), indent=2))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    result = evaluate_state(state, args.now, for_wave=args.for_wave)
    print(json.dumps(result, indent=2))
    return 0 if result["action"] == "continue" else WRAP_UP_EXIT_CODE


def cmd_status(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    cfg = None
    resolved_cfg = _resolve_config_path_for_status(state_path, state.get("config_path"))
    if resolved_cfg and os.path.exists(resolved_cfg):
        cfg = load_json(resolved_cfg)
    summary = {
        "evaluation": evaluate_state(state, args.now, for_wave=True),
        "config_path": state.get("config_path"),
        "config": cfg,
        "waves": state.get("waves", []),
        "rounds": state.get("rounds", []),
    }
    print(json.dumps(summary, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Project config, stop-condition, and checkpoint controller for auto-refine."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("init-config", help="Create and validate .auto-refine/config.json.")
    p_cfg.add_argument("--config", required=True)
    p_cfg.add_argument("--app-name", required=True)
    p_cfg.add_argument("--platform", required=True)
    p_cfg.add_argument("--target-devices", default="")
    p_cfg.add_argument("--hig-standard", default="")
    p_cfg.add_argument("--principle", action="append", default=[], help="Repeatable design principle.")
    p_cfg.add_argument("--auditor-model", default="pro")
    p_cfg.add_argument("--auditor-reasoning-effort", default="high")
    p_cfg.add_argument("--record-command", default=None)
    p_cfg.add_argument("--ui-test-command", required=True)
    p_cfg.add_argument("--full-test-command", required=True)
    p_cfg.add_argument("--static-check-command", default=None)
    p_cfg.add_argument("--deploy-command", default=None)
    p_cfg.add_argument("--ledger-path", default=None)
    p_cfg.add_argument(
        "--ledger-target",
        default=None,
        help="Optional target identifier to derive playtest-ledger-<target>.md when --ledger-path is omitted.",
    )
    p_cfg.set_defaults(func=cmd_init_config)

    p_val = sub.add_parser("validate-config", help="Validate an existing .auto-refine/config.json.")
    p_val.add_argument("--config", required=True)
    p_val.set_defaults(func=cmd_validate_config)

    p_init = sub.add_parser("init", help="Initialize run controller state.")
    p_init.add_argument("--state", "--state-file", dest="state", default=None, help="Path to state JSON file.")
    p_init.add_argument("--session-dir", default=None, help="Session directory containing state.json.")
    p_init.add_argument("--config", default=None, help="Optional path to .auto-refine/config.json.")
    p_init.add_argument("--mode", required=True, choices=["rounds", "until", "hybrid"])
    p_init.add_argument("--rounds", type=int, default=None, help="Target round count.")
    p_init.add_argument("--until", default=None, help="Deadline time ('HH:MM' or ISO-8601).")
    p_init.add_argument("--tz", default="UTC", help="IANA timezone name (e.g. 'UTC').")
    p_init.add_argument("--buffer-minutes", type=int, default=20, help="Wrap-up buffer before deadline.")
    p_init.add_argument("--wave-size", type=int, default=5, help="Rounds per wave checkpoint.")
    p_init.add_argument("--default-round-sec", type=float, default=180.0, help="Initial round estimate.")
    p_init.add_argument("--now", default=None, help="Optional current-time override for testing.")
    p_init.set_defaults(func=cmd_init)

    p_start = sub.add_parser("start-round", help="Record start timestamp for an in-progress round.")
    p_start.add_argument("--state", "--state-file", dest="state", default=None)
    p_start.add_argument("--session-dir", default=None)
    p_start.add_argument("--round-id", required=True)
    p_start.add_argument("--wave", type=int, default=None)
    p_start.add_argument("--now", default=None)
    p_start.set_defaults(func=cmd_start_round)

    p_rec = sub.add_parser("record-round", help="Record a completed round result and duration.")
    p_rec.add_argument("--state", "--state-file", dest="state", default=None)
    p_rec.add_argument("--session-dir", default=None)
    p_rec.add_argument("--round-id", required=True)
    p_rec.add_argument("--wave", type=int, default=None)
    p_rec.add_argument("--status", required=True, choices=["pass", "fail", "deferred"])
    p_rec.add_argument("--duration-sec", type=float, default=None)
    p_rec.add_argument("--audited-frames", default="")
    p_rec.add_argument(
        "--validate-audited-frames",
        action="store_true",
        help="Fail with exit code 2 if any path in --audited-frames does not exist on disk.",
    )
    p_rec.add_argument("--notes", default="")
    p_rec.add_argument("--now", default=None)
    p_rec.set_defaults(func=cmd_record_round)

    p_wave = sub.add_parser("record-wave", help="Record a banked wave commit checkpoint.")
    p_wave.add_argument("--state", "--state-file", dest="state", default=None)
    p_wave.add_argument("--session-dir", default=None)
    p_wave.add_argument("--wave", type=int, required=True)
    p_wave.add_argument("--commit", required=True)
    p_wave.add_argument("--rounds", default="", help="Comma-separated round IDs in this wave.")
    p_wave.add_argument("--notes", default="")
    p_wave.add_argument("--now", default=None)
    p_wave.set_defaults(func=cmd_record_wave)

    p_chk = sub.add_parser("check", help="Check whether to continue or wrap up (exit 0 or 10).")
    p_chk.add_argument("--state", "--state-file", dest="state", default=None)
    p_chk.add_argument("--session-dir", default=None)
    p_chk.add_argument("--for-wave", action="store_true", help="Compute recommended next wave size.")
    p_chk.add_argument("--now", default=None)
    p_chk.set_defaults(func=cmd_check)

    p_st = sub.add_parser("status", help="Print full controller state and pacing summary.")
    p_st.add_argument("--state", "--state-file", dest="state", default=None)
    p_st.add_argument("--session-dir", default=None)
    p_st.add_argument("--now", default=None)
    p_st.set_defaults(func=cmd_status)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
