#!/usr/bin/env python3
"""
Project configuration, stop-condition, wave-pacing, and checkpoint controller
for auto-refine runs.

Subcommands:
  - init-config:       Write `.auto-refine/config.json` from CLI flags.
  - validate-config:   Validate required fields and schema of `.auto-refine/config.json`.
  - init:              Initialize `.auto-refine/state.json` with stop policy & optional config ref.
  - bootstrap-session: Validate config (or freeze intake deadline with `--allow-pending-config`),
                       allocate `run-1/`, initialize `state.json`, lock source, and atomically update `active_session.json`.
  - start-round:       Record start timestamp for an in-progress round.
  - record-round:      Record a round result, duration, wave index, and audited frame paths.
  - record-wave:       Record a banked wave checkpoint with commit SHA and included round IDs.
  - check:             Evaluate stop/pacing rules (exit 0 to continue, exit 10 to wrap up, exit 2 on integrity errors).
  - status:            Emit full state, config summary, waves, and round history as JSON.
  - extend:            Monotonically extend an active session's deadline and/or target rounds.
  - finalize-session:  Validate map, build offline report, ensure report server, and emit consolidated JSON.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import fcntl
import importlib
import json
import os
import re
import shutil
import sys
from typing import Any, Iterator
from zoneinfo import ZoneInfo

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_sibling_module(name: str) -> Any:
    """Lazily import a sibling script module from `core/scripts/`."""
    if SCRIPTS_DIR not in sys.path:
        sys.path.insert(0, SCRIPTS_DIR)
    return importlib.import_module(name)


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


class SessionIntegrityError(RuntimeError):
    """Raised when session ledgers or capability gates fail closed."""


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
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def save_json(path: str, payload: dict[str, Any]) -> None:
    """Atomically persist a JSON payload to disk."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp_path, path)


@contextmanager
def _locked_state_file(state_path: str) -> Iterator[None]:
    """Serialize concurrent read-modify-write operations on `state.json`."""
    lock_path = f"{os.path.abspath(state_path)}.lock"
    parent = os.path.dirname(lock_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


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


def _inspect_session_artifacts(session_dir: str) -> dict[str, Any]:
    """
    Inspect `brief.json`, `behaviors.json`, and `exploration_map.json` inside `session_dir`,
    failing closed with `SessionIntegrityError` on corrupted JSON or failed capability gates.
    """
    s_abs = os.path.abspath(session_dir)
    brief_path = os.path.join(s_abs, "brief.json")
    behaviors_path = os.path.join(s_abs, "behaviors.json")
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

    interaction_pairs = _load_sibling_module("interaction_pairs")
    beh_summary: dict[str, Any] | None = None
    if os.path.isfile(behaviors_path):
        try:
            beh_summary = interaction_pairs.summarize_behaviors(behaviors_path)
        except (OSError, ValueError) as exc:
            raise SessionIntegrityError(f"Corrupted behaviors.json at {behaviors_path}: {exc}") from exc

    pair_coverage: dict[str, Any] | None = None
    if os.path.isfile(map_path):
        try:
            map_data = load_json(map_path)
            pair_coverage = interaction_pairs.summarize_pairs_in_map(map_data)
        except (OSError, ValueError) as exc:
            raise SessionIntegrityError(f"Corrupted exploration_map.json at {map_path}: {exc}") from exc

    prod_a = (brief or {}).get("product_a") or {}
    is_paired = bool(brief and not prod_a.get("self_reference", True))
    has_source_tracking = bool(is_paired or (beh_summary and beh_summary.get("total", 0) > 0) or pair_coverage)

    return {
        "brief": brief,
        "is_paired": is_paired,
        "has_source_tracking": has_source_tracking,
        "beh_summary": beh_summary,
        "pair_coverage": pair_coverage,
    }


def evaluate_state(
    state: dict[str, Any],
    now_override: str | None = None,
    for_wave: bool = False,
    session_dir: str | None = None,
) -> dict[str, Any]:
    """
    Single authoritative evaluator for stop policy, deadline buffer, capability gates,
    observed behavior completion, and interaction-pair coverage.
    """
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

    completion_extra: dict[str, Any] = {}
    if session_dir:
        artifacts = _inspect_session_artifacts(session_dir)
        beh_summary = artifacts["beh_summary"]
        pair_cov = artifacts["pair_coverage"]
        is_paired = artifacts["is_paired"]

        if artifacts["has_source_tracking"]:
            tot_beh = int(beh_summary["total"]) if beh_summary else 0
            impl_beh = int(beh_summary["implemented_count"]) if beh_summary else 0
            rem_beh = int(beh_summary["remaining_count"]) if beh_summary else 0

            if is_paired and tot_beh == 0:
                behaviors_ready = False
            elif tot_beh > 0:
                behaviors_ready = bool(beh_summary and beh_summary["all_implemented"])
            else:
                behaviors_ready = True

            pairs_ready = True
            unmatched_cnt = 0
            if pair_cov is not None:
                unmatched_cnt = int(pair_cov.get("unmatched_count") or 0)
                by_st = pair_cov.get("by_state") or {}
                by_vd = pair_cov.get("by_verdict") or {}
                if (
                    unmatched_cnt > 0
                    or int(by_st.get("not_captured") or 0) > 0
                    or int(by_vd.get("missing") or 0) > 0
                    or int(by_vd.get("unresolved") or 0) > 0
                    or int(by_vd.get("unjudged") or 0) > 0
                ):
                    pairs_ready = False

            all_ready = behaviors_ready and pairs_ready
            if not all_ready:
                if action == "wrap_up" and mode == "rounds":
                    action = "continue"
                    if is_paired and tot_beh == 0:
                        reason = "behaviors_not_recorded_yet"
                    elif not behaviors_ready:
                        reason = f"behaviors_incomplete ({impl_beh}/{tot_beh} implemented)"
                    else:
                        reason = f"interaction_pairs_incomplete (unmatched={unmatched_cnt})"
                    recommended_wave_size = min(wave_size, max(1, rem_beh or 1))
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
            }
            if beh_summary and not behaviors_ready and completion_status == "incomplete":
                completion_extra["missing_behaviors"] = beh_summary["missing_behaviors"]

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
    """
    Evaluate session completion status for report rendering and finalizers,
    sharing the exact `evaluate_state` contract when `state.json` exists.
    """
    s_abs = os.path.abspath(session_dir)
    state_path = os.path.join(s_abs, "state.json")
    if os.path.isfile(state_path):
        state = load_json(state_path)
        ev = evaluate_state(state, now_override=now_override, for_wave=True, session_dir=s_abs)
        status = ev.get("completion_status") or ("complete" if ev["action"] == "wrap_up" else "in_progress")
        return {"completion_status": status, "evaluation": ev}

    artifacts = _inspect_session_artifacts(s_abs)
    beh_summary = artifacts["beh_summary"]
    pair_cov = artifacts["pair_coverage"]
    if artifacts["is_paired"] and (not beh_summary or beh_summary.get("total", 0) == 0):
        return {"completion_status": "in_progress", "evaluation": None}
    if beh_summary and not beh_summary["all_implemented"]:
        return {"completion_status": "incomplete", "evaluation": None}
    if pair_cov and (
        pair_cov["unmatched_count"] > 0
        or pair_cov["by_state"].get("not_captured", 0) > 0
        or pair_cov["by_verdict"].get("missing", 0) > 0
        or pair_cov["by_verdict"].get("unresolved", 0) > 0
        or pair_cov["by_verdict"].get("unjudged", 0) > 0
    ):
        return {"completion_status": "incomplete", "evaluation": None}
    return {"completion_status": "complete", "evaluation": None}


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


def _validate_policy_args(args: argparse.Namespace) -> tuple[ZoneInfo, dt.datetime]:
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


def _build_initial_state(
    args: argparse.Namespace,
    state_path: str,
    *,
    allow_pending_config: bool = False,
) -> tuple[dict[str, Any], dt.datetime]:
    tz, now = _validate_policy_args(args)

    config_path: str | None = None
    config_pending = False
    if args.config:
        if allow_pending_config and not os.path.isfile(args.config):
            state_dir = os.path.dirname(os.path.abspath(state_path))
            config_path = os.path.relpath(os.path.abspath(args.config), state_dir)
            config_pending = True
        else:
            try:
                cfg = load_json(args.config)
            except (OSError, ValueError) as exc:
                raise SystemExit(f"Invalid or missing config at {args.config}: {exc}") from exc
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


def cmd_init(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state, now = _build_initial_state(args, state_path)
    save_json(state_path, state)
    ensure_auto_refine_gitignore(state_path)
    write_active_session_pointer(state_path, now.isoformat())
    sdir = os.path.dirname(os.path.abspath(state_path))
    print(json.dumps(evaluate_state(state, args.now, for_wave=True, session_dir=sdir), indent=2))
    return 0


def cmd_bootstrap_session(args: argparse.Namespace) -> int:
    _validate_policy_args(args)
    src_path = getattr(args, "source_path", None)
    if src_path and not os.path.exists(src_path):
        raise SystemExit(f"Source artifact not found at {src_path}")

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

    product = args.product.strip() or str(cfg["app_name"])
    platform = args.platform.strip() or str(cfg["platform"])
    target_devices = cfg.get("target_devices") or []
    default_device = str(target_devices[0]) if isinstance(target_devices, list) and target_devices else ""
    device = args.device.strip() or default_device

    record_ios_probe = _load_sibling_module("record_ios_probe")
    manifest = record_ios_probe.init_session_and_run(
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
        state, now = _build_initial_state(args, state_path, allow_pending_config=allow_pending)
        save_json(state_path, state)
        ensure_auto_refine_gitignore(state_path)

        exploration_map_path: str | None = None
        if args.root_screen:
            exploration_map = _load_sibling_module("exploration_map")
            exploration_map_path = os.path.join(session_dir, "exploration_map.json")
            exploration_map.init_exploration_map(
                map_path=exploration_map_path,
                session_id=session_id,
                app_name=product,
                platform=platform,
                root_screen=args.root_screen,
                root_title=args.root_title,
                discovery_sources=args.discovery_source or None,
            )

        brief_path: str | None = None
        has_brief_inputs = any(
            [
                src_path,
                getattr(args, "source_kind", None),
                getattr(args, "source_platform", None),
                getattr(args, "instruction", None),
                getattr(args, "target_version", None),
                getattr(args, "ui_technology", None),
                getattr(args, "previous_session_dir", None),
                allow_pending,
            ]
        )
        if has_brief_inputs:
            session_brief = _load_sibling_module("session_brief")
            brief_path = os.path.join(session_dir, "brief.json")
            session_brief.init_or_update_brief(
                brief_path,
                source_kind=getattr(args, "source_kind", None),
                source_platform=getattr(args, "source_platform", None),
                source_label=getattr(args, "source_label", None),
                source_path=src_path,
                self_reference=(False if src_path else True),
                instructions=getattr(args, "instruction", None) or [],
                target_platform=platform,
                target_version=getattr(args, "target_version", None),
                ui_technology=getattr(args, "ui_technology", None),
                created_from_scratch=True if allow_pending else None,
                previous_session_dir=getattr(args, "previous_session_dir", None),
            )
            if src_path:
                lock_meta = session_brief.lock_source_artifact(
                    session_dir=session_dir,
                    source_path=src_path,
                    kind=getattr(args, "source_kind", None) or "html_wireframe",
                    label=getattr(args, "source_label", None) or "",
                    self_reference=False,
                )
                brief_obj = session_brief.load_json(brief_path)
                brief_obj["product_a"].update(
                    {
                        "locked_path": lock_meta["locked_path"],
                        "entry_path": lock_meta["entry_path"],
                        "sha256": lock_meta["sha256"],
                        "locked_at": lock_meta["locked_at"],
                    }
                )
                session_brief.save_json(brief_path, brief_obj)
    except Exception:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise

    # Update active_session.json ONLY after every bootstrap step succeeds.
    write_active_session_pointer(state_path, now.isoformat())

    payload = {
        "session_id": session_id,
        "session_dir": session_dir,
        "run_dir": run_dir,
        "state_path": state_path,
        "config_path": os.path.abspath(args.config),
        "config_pending": allow_pending and not os.path.isfile(args.config),
        "ledger_path": str(cfg.get("ledger_path") or "playtest-ledger.md"),
        "exploration_map_path": exploration_map_path,
        "brief_path": brief_path,
        "evaluation": evaluate_state(state, args.now, for_wave=True, session_dir=session_dir),
    }
    print(json.dumps(payload, indent=2))
    return 0


def cmd_finalize_session(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    session_dir = os.path.dirname(os.path.abspath(state_path))
    session_id = os.path.basename(session_dir)
    runs_root = os.path.dirname(session_dir)
    map_path = os.path.join(session_dir, "exploration_map.json")

    eval_out = evaluate_state(state, args.now, for_wave=True, session_dir=session_dir)

    report_payload: dict[str, Any] | None = None
    map_summary: dict[str, Any] | None = None
    if os.path.isfile(map_path):
        exploration_map = _load_sibling_module("exploration_map")
        validation = exploration_map.validate_map(map_path)
        if not validation.get("valid"):
            print(json.dumps(validation, indent=2), file=sys.stderr)
            return 2
        build_report = _load_sibling_module("build_report")
        report_payload = build_report.build_report(session_dir)
        map_summary = exploration_map.summarize_map(map_path)

    server_payload: dict[str, Any] | None = None
    if not args.no_serve and report_payload is not None:
        serve_reports = _load_sibling_module("serve_reports")
        server_payload = serve_reports.ensure_server(
            runs_root,
            host=args.host,
            port=args.port,
            session_id=session_id,
        )

    behaviors_path = os.path.join(session_dir, "behaviors.json")
    behavior_summary: dict[str, Any] | None = None
    if os.path.isfile(behaviors_path):
        behavior_summary = _load_sibling_module("interaction_pairs").summarize_behaviors(behaviors_path)

    authoritative_status = eval_out.get("completion_status") or (
        "complete" if eval_out["action"] == "wrap_up" else "in_progress"
    )
    summary: dict[str, Any] = {
        "session_id": session_id,
        "session_dir": session_dir,
        "completion_status": authoritative_status,
        "evaluation": eval_out,
        "waves": state.get("waves", []),
        "rounds": state.get("rounds", []),
        "exploration_summary": map_summary,
        "report": report_payload,
        "server": server_payload,
    }
    if behavior_summary is not None:
        summary["behavior_summary"] = behavior_summary
    print(json.dumps(summary, indent=2))
    return 0


def cmd_start_round(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    with _locked_state_file(state_path):
        state = load_json(state_path)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        active_rounds: dict[str, Any] = state.setdefault("active_rounds", {})
        round_entry: dict[str, Any] = {
            "round_id": args.round_id,
            "wave": args.wave,
            "started_at": now.isoformat(),
        }
        if getattr(args, "path_id", None):
            round_entry["path_id"] = str(args.path_id).strip()
        if getattr(args, "run_dir", None):
            round_entry["run_dir"] = str(args.run_dir).strip()
        active_rounds[args.round_id] = round_entry
        save_json(state_path, state)
    print(json.dumps({"state_path": os.path.abspath(state_path), **round_entry}, indent=2))
    return 0


def cmd_record_round(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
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

    with _locked_state_file(state_path):
        state = load_json(state_path)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        rounds: list[dict[str, Any]] = state.setdefault("rounds", [])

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
        prev_entry = rounds[existing_idx] if existing_idx is not None else {}
        resolved_path_id = (
            str(args.path_id).strip()
            if getattr(args, "path_id", None) and str(args.path_id).strip()
            else str(
                (active_entry or {}).get("path_id")
                or prev_entry.get("path_id")
                or ""
            ).strip()
        )
        resolved_run_dir = (
            str(args.run_dir).strip()
            if getattr(args, "run_dir", None) and str(args.run_dir).strip()
            else str(
                (active_entry or {}).get("run_dir")
                or prev_entry.get("run_dir")
                or ""
            ).strip()
        )
        defect_ids = [
            d.strip()
            for d in str(getattr(args, "defect_ids", "") or "").split(",")
            if d.strip()
        ]
        if not defect_ids and isinstance(prev_entry.get("defect_ids"), list):
            defect_ids = [str(d).strip() for d in prev_entry["defect_ids"] if str(d).strip()]
        if resolved_path_id:
            entry["path_id"] = resolved_path_id
        if resolved_run_dir:
            entry["run_dir"] = resolved_run_dir
        if defect_ids:
            entry["defect_ids"] = defect_ids
        if existing_idx is not None:
            rounds[existing_idx] = entry
        else:
            rounds.append(entry)

        save_json(state_path, state)

    map_path = os.path.join(os.path.dirname(os.path.abspath(state_path)), "exploration_map.json")
    if os.path.isfile(map_path):
        try:
            exploration_map = _load_sibling_module("exploration_map")
            map_data = exploration_map.load_map(map_path)
            known_pids = {
                str(p.get("path_id") or "")
                for p in (map_data.get("paths") or [])
                if isinstance(p, dict) and p.get("path_id")
            }
            sync_pid = resolved_path_id if resolved_path_id in known_pids else None
            exploration_map.upsert_round(
                map_path=map_path,
                round_id=args.round_id,
                wave=args.wave,
                path_id=sync_pid,
                status=args.status,
                duration_sec=total_duration_sec if total_duration_sec is not None else resolved_duration_sec,
                run_dir=resolved_run_dir or None,
                defect_ids=defect_ids or None,
                notes=args.notes or None,
                recorded_at=now.isoformat(),
            )
        except Exception:
            pass

    sdir = os.path.dirname(os.path.abspath(state_path))
    print(json.dumps(evaluate_state(state, args.now, for_wave=True, session_dir=sdir), indent=2))
    return 0


def cmd_record_wave(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    with _locked_state_file(state_path):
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
    sdir = os.path.dirname(os.path.abspath(state_path))
    print(json.dumps(evaluate_state(state, args.now, for_wave=True, session_dir=sdir), indent=2))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    sdir = os.path.dirname(os.path.abspath(state_path))
    result = evaluate_state(state, args.now, for_wave=args.for_wave, session_dir=sdir)
    print(json.dumps(result, indent=2))
    return 0 if result["action"] == "continue" else WRAP_UP_EXIT_CODE


def cmd_status(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    sdir = os.path.dirname(os.path.abspath(state_path))
    cfg = None
    resolved_cfg = _resolve_config_path_for_status(state_path, state.get("config_path"))
    if resolved_cfg and os.path.exists(resolved_cfg):
        cfg = load_json(resolved_cfg)
    summary = {
        "evaluation": evaluate_state(state, args.now, for_wave=True, session_dir=sdir),
        "config_path": state.get("config_path"),
        "config": cfg,
        "waves": state.get("waves", []),
        "rounds": state.get("rounds", []),
    }
    print(json.dumps(summary, indent=2))
    return 0


def cmd_extend(args: argparse.Namespace) -> int:
    """Monotonically extend a running session's deadline and/or target round count under file lock."""
    state_path = _resolve_state_path(args)
    if not args.until and args.hours is None and args.add_rounds is None:
        raise SystemExit("extend requires at least one of --until, --hours, or --add-rounds")

    with _locked_state_file(state_path):
        state = load_json(state_path)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)

        stored_buf = state.get("buffer_minutes")
        buf_min = (
            args.buffer_minutes
            if args.buffer_minutes is not None
            else (int(stored_buf) if stored_buf is not None else 20)
        )
        if buf_min < 0:
            raise SystemExit("--buffer-minutes must be >= 0")

        if args.until or args.hours is not None:
            old_deadline_iso = state.get("deadline")
            old_deadline_utc = (
                dt.datetime.fromisoformat(old_deadline_iso).astimezone(dt.timezone.utc)
                if old_deadline_iso
                else None
            )
            if args.until:
                new_deadline = parse_clock_or_iso(args.until, tz, now)
                new_deadline_utc = new_deadline.astimezone(dt.timezone.utc)
                if old_deadline_utc is not None and new_deadline_utc < old_deadline_utc:
                    raise SystemExit(
                        f"Refusing to shrink existing deadline ({old_deadline_iso}) to earlier time ({new_deadline.isoformat()})."
                    )
            else:
                if float(args.hours) <= 0:
                    raise SystemExit("--hours must be > 0")
                now_utc = now.astimezone(dt.timezone.utc)
                base_utc = old_deadline_utc if (old_deadline_utc and old_deadline_utc >= now_utc) else now_utc
                new_deadline_utc = base_utc + dt.timedelta(seconds=round(float(args.hours) * 3600.0))
                new_deadline = new_deadline_utc.astimezone(tz)

            new_cutoff_utc = new_deadline_utc - dt.timedelta(minutes=buf_min)
            new_cutoff = new_cutoff_utc.astimezone(tz)
            state["deadline"] = new_deadline.isoformat()
            state["cutoff"] = new_cutoff.isoformat()
            state["buffer_minutes"] = buf_min
            if state.get("mode") == "rounds":
                state["mode"] = "hybrid"

        if args.add_rounds is not None:
            if int(args.add_rounds) <= 0:
                raise SystemExit("--add-rounds must be a positive integer")
            passed_rounds = sum(1 for r in (state.get("rounds") or []) if r.get("status") == "pass")
            prev_target = state.get("target_rounds")
            base_rounds = max(int(prev_target), passed_rounds) if prev_target is not None else passed_rounds
            state["target_rounds"] = base_rounds + int(args.add_rounds)
            if state.get("mode") == "until":
                state["mode"] = "hybrid"

        save_json(state_path, state)

    sdir = os.path.dirname(os.path.abspath(state_path))
    print(json.dumps(evaluate_state(state, args.now, for_wave=True, session_dir=sdir), indent=2))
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
    p_start.add_argument("--path-id", default=None, help="Optional exploration path ID bound to this round.")
    p_start.add_argument("--run-dir", default=None, help="Optional capture run directory bound to this round.")
    p_start.add_argument("--now", default=None)
    p_start.set_defaults(func=cmd_start_round)

    p_rec = sub.add_parser("record-round", help="Record a completed round result and duration.")
    p_rec.add_argument("--state", "--state-file", dest="state", default=None)
    p_rec.add_argument("--session-dir", default=None)
    p_rec.add_argument("--round-id", required=True)
    p_rec.add_argument("--wave", type=int, default=None)
    p_rec.add_argument("--path-id", default=None, help="Optional exploration path ID exercised in this round.")
    p_rec.add_argument("--run-dir", default=None, help="Optional capture run directory for this round.")
    p_rec.add_argument("--defect-ids", default="", help="Optional comma-separated defect IDs resolved in this round.")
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

    p_boot = sub.add_parser(
        "bootstrap-session",
        help="Validate config, allocate run-1/, initialize state.json, and optionally lock source & exploration_map.json.",
    )
    p_boot.add_argument("--config", default=".auto-refine/config.json", help="Path to .auto-refine/config.json.")
    p_boot.add_argument(
        "--allow-pending-config",
        action="store_true",
        help="Freeze session deadline/state at intake before from-scratch project creation writes config.json.",
    )
    p_boot.add_argument("--runs-root", default=".auto-refine/runs", help="Root directory for session runs.")
    p_boot.add_argument("--task", required=True, help="Task name or slug for the session.")
    p_boot.add_argument("--product", default="", help="Optional product override (required with --allow-pending-config).")
    p_boot.add_argument("--platform", default="", help="Optional platform override (required with --allow-pending-config).")
    p_boot.add_argument("--device", default="", help="Optional device override (defaults to first target_devices entry).")
    p_boot.add_argument("--mode", required=True, choices=["rounds", "until", "hybrid"])
    p_boot.add_argument("--rounds", type=int, default=None, help="Target round count.")
    p_boot.add_argument("--until", default=None, help="Deadline time ('HH:MM' or ISO-8601).")
    p_boot.add_argument("--tz", default="UTC", help="IANA timezone name (e.g. 'UTC').")
    p_boot.add_argument("--buffer-minutes", type=int, default=20, help="Wrap-up buffer before deadline.")
    p_boot.add_argument("--wave-size", type=int, default=5, help="Rounds per wave checkpoint.")
    p_boot.add_argument("--default-round-sec", type=float, default=180.0, help="Initial round estimate.")
    p_boot.add_argument("--root-screen", default=None, help="Optional single launch screen slug to init exploration_map.json.")
    p_boot.add_argument("--root-title", default=None, help="Optional human-readable title for --root-screen.")
    p_boot.add_argument("--discovery-source", action="append", default=[], help="Repeatable map discovery source.")
    p_boot.add_argument("--source-path", default=None, help="Optional source prototype/wireframe path to lock for this session.")
    p_boot.add_argument("--source-kind", default=None, help="Optional source kind (html_wireframe, html_prototype, prototype, wireframe, app).")
    p_boot.add_argument("--source-platform", default=None, help="Optional runtime platform for a non-HTML source prototype/app.")
    p_boot.add_argument("--source-label", default=None, help="Optional human label for the source artifact.")
    p_boot.add_argument("--instruction", action="append", default=[], help="Repeatable verbatim user instruction quote.")
    p_boot.add_argument("--target-version", default=None, help="Target platform version (e.g. '27').")
    p_boot.add_argument("--ui-technology", default=None, help="Target UI technology (e.g. 'AppKit', 'Mac Catalyst', 'UIKit').")
    p_boot.add_argument("--previous-session-dir", default=None, help="Previous session directory when syncing an edited prototype.")
    p_boot.add_argument("--now", default=None, help="Optional current-time override for testing.")
    p_boot.set_defaults(func=cmd_bootstrap_session)

    p_ext = sub.add_parser(
        "extend",
        help="Extend an active session's deadline or target rounds while keeping recorded rounds and waves.",
    )
    p_ext.add_argument("--state", "--state-file", dest="state", default=None)
    p_ext.add_argument("--session-dir", default=None)
    p_ext.add_argument("--until", default=None, help="New deadline ('HH:MM' or ISO-8601).")
    p_ext.add_argument("--hours", type=float, default=None, help="Hours to add to current deadline (or now).")
    p_ext.add_argument("--add-rounds", type=int, default=None, help="Additional target rounds to add.")
    p_ext.add_argument("--buffer-minutes", type=int, default=None, help="Optional updated wrap-up buffer.")
    p_ext.add_argument("--now", default=None)
    p_ext.set_defaults(func=cmd_extend)

    p_fin = sub.add_parser(
        "finalize-session",
        help="Validate exploration_map.json, build the offline report, ensure the report server, and print consolidated status.",
    )
    p_fin.add_argument("--state", "--state-file", dest="state", default=None)
    p_fin.add_argument("--session-dir", default=None)
    p_fin.add_argument("--no-serve", action="store_true", help="Skip ensuring the background HTTP report server.")
    p_fin.add_argument("--host", default="0.0.0.0", help="Bind host when ensuring the report server.")
    p_fin.add_argument("--port", type=int, default=None, help="Optional port override when ensuring the report server.")
    p_fin.add_argument("--now", default=None, help="Optional current-time override for testing.")
    p_fin.set_defaults(func=cmd_finalize_session)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except SessionIntegrityError as exc:
        print(json.dumps({"valid": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 2
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
