"""Project config schema, pacing evaluation, and session lifecycle controller (Layer 3)."""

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
    compute_incremental_scope, init_or_update_brief, lock_source_artifact,
    resolve_baseline_path, write_session_manifest,
)

WRAP_UP_EXIT_CODE = 10
REQUIRED_CONFIG_KEYS = ("app_name", "platform", "design_principles", "ui_test_command", "full_test_command")
OPTIONAL_STRING_KEYS = (
    "record_command", "hig_standard", "auditor_model", "auditor_reasoning_effort",
    "static_check_command", "deploy_command", "ledger_path",
)
_NON_EMPTY_OPTIONAL_KEYS = frozenset({"record_command", "auditor_model", "auditor_reasoning_effort"})


class SessionIntegrityError(RuntimeError):
    """Raised when session ledgers, pointers, or capability gates fail closed."""


# ---------------------------------------------------------------------------
# Pure module helpers
# ---------------------------------------------------------------------------


def _split_csv(raw: Any) -> list[str]:
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def _clean_optional_id(raw: Any) -> str:
    """Normalize an optional string identifier, treating falsy non-strings (e.g., 0, False) as omitted."""
    if not raw or isinstance(raw, bool):
        return ""
    return str(raw).strip()


def _parse_iso_utc(raw: str, tz: ZoneInfo) -> dt.datetime:
    """Parse an ISO-8601 timestamp (including trailing 'Z' or naive strings) into UTC."""
    parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    localized = parsed.replace(tzinfo=tz) if parsed.tzinfo is None else parsed
    return localized.astimezone(dt.timezone.utc)


def _state_tz_now(state: dict[str, Any], now_override: str | None) -> tuple[ZoneInfo, dt.datetime]:
    tz = ZoneInfo(state.get("timezone") or "UTC")
    return tz, resolve_now(now_override, tz)


def _find_auto_refine_root(path: str) -> str | None:
    cur = os.path.abspath(path)
    while os.path.basename(cur) != ".auto-refine":
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return cur


def _load_checked_json(path: str, label: str, loader: Any = load_json) -> dict[str, Any]:
    try:
        return loader(path)
    except (OSError, ValueError) as exc:
        raise SessionIntegrityError(f"Corrupted {label} at {path}: {exc}") from exc


def _upsert_by_key(items: list[dict[str, Any]], key: str, value: Any, entry: dict[str, Any]) -> None:
    for idx, existing in enumerate(items):
        if existing.get(key) == value:
            items[idx] = entry
            return
    items.append(entry)


# ---------------------------------------------------------------------------
# Domain objects
# ---------------------------------------------------------------------------


class ActiveSessionPointer:
    """Reads, writes, and resolves the `<auto_refine_root>/active_session.json` pointer."""

    @classmethod
    def iter_run_state_paths(cls, auto_refine_root: str) -> list[str]:
        runs_dir = os.path.join(auto_refine_root, "runs")
        if not os.path.isdir(runs_dir):
            return []
        paths: list[str] = []
        for entry in sorted(os.listdir(runs_dir)):
            if entry.startswith("."):
                continue
            state_path = os.path.join(runs_dir, entry, "state.json")
            if os.path.isfile(state_path):
                paths.append(os.path.abspath(state_path))
        return paths

    @classmethod
    def read(
        cls, auto_refine_root: str, ptr_path: str, *, strict: bool = False
    ) -> tuple[str | None, dict[str, Any] | None]:
        try:
            data = load_json(ptr_path)
        except (OSError, ValueError) as exc:
            if strict:
                raise SessionIntegrityError(f"Corrupted active_session.json at {ptr_path}: {exc}") from exc
            return (None, None)

        raw_path = data.get("state_path") if isinstance(data, dict) else None
        if not isinstance(raw_path, str) or not raw_path.strip():
            if strict:
                raise SessionIntegrityError(f"Invalid active_session.json at {ptr_path}: missing 'state_path'.")
            return (None, data)

        resolved = raw_path if os.path.isabs(raw_path) else os.path.join(auto_refine_root, raw_path)
        return (os.path.abspath(resolved), data)

    @classmethod
    def write(cls, state_path: str, now_iso: str, *, finalized: bool = False) -> str | None:
        auto_refine_root = _find_auto_refine_root(state_path)
        if auto_refine_root is None:
            return None
        ptr_path = os.path.join(auto_refine_root, "active_session.json")
        save_json(ptr_path, {"state_path": os.path.abspath(state_path), "updated_at": now_iso, "finalized": bool(finalized)})
        return ptr_path

    @classmethod
    def list_unfinalized_runs(cls, auto_refine_root: str) -> list[str]:
        active: list[str] = []
        for state_path in cls.iter_run_state_paths(auto_refine_root):
            try:
                state_data = load_json(state_path)
                if isinstance(state_data, dict) and not state_data.get("finalized_at"):
                    active.append(state_path)
            except (OSError, ValueError):
                active.append(state_path)
        return active

    @classmethod
    def resolve_state_path(cls, start_dir: str | None = None) -> str | None:
        """Walk upward from `start_dir` to locate a single unfinalized `.auto-refine` session `state.json`."""
        cur = os.path.abspath(start_dir or os.getcwd())
        while True:
            candidate_root = os.path.join(cur, ".auto-refine")
            unfinalized = cls.list_unfinalized_runs(candidate_root)
            if len(unfinalized) > 1:
                names = [os.path.basename(os.path.dirname(p)) for p in unfinalized]
                runs_dir = os.path.join(candidate_root, "runs")
                raise SessionIntegrityError(
                    f"Multiple unfinalized sessions exist under '{runs_dir}' ({names}); "
                    "pass --session-dir or --state explicitly."
                )

            ptr_path = os.path.join(candidate_root, "active_session.json")
            if os.path.isfile(ptr_path):
                resolved, data = cls.read(candidate_root, ptr_path, strict=True)
                assert resolved is not None and data is not None
                if not os.path.isfile(resolved):
                    raise SessionIntegrityError(f"Active session state file referenced by {ptr_path} does not exist: {resolved}")
                state_obj = _load_checked_json(resolved, "state.json")
                if bool(data.get("finalized")) or (isinstance(state_obj, dict) and state_obj.get("finalized_at")):
                    raise SessionIntegrityError(
                        f"Active session at '{os.path.dirname(resolved)}' is already finalized; "
                        "bootstrap a new session or pass --session-dir explicitly."
                    )
                return resolved

            direct_state = os.path.join(candidate_root, "state.json")
            if os.path.isfile(direct_state):
                direct_obj = _load_checked_json(direct_state, "state.json")
                if isinstance(direct_obj, dict) and direct_obj.get("finalized_at"):
                    raise SessionIntegrityError(f"Session at '{candidate_root}' is already finalized; pass --state explicitly.")
                return os.path.abspath(direct_state)

            parent = os.path.dirname(cur)
            if parent == cur:
                return None
            cur = parent


class ProjectConfig:
    """Validates, loads, builds, and synchronizes `.auto-refine/config.json`."""

    @classmethod
    def validate(cls, cfg: dict[str, Any]) -> list[str]:
        """Return schema validation errors (empty list means valid)."""
        errors: list[str] = []
        for key in REQUIRED_CONFIG_KEYS:
            val = cfg.get(key)
            if key == "design_principles":
                if not isinstance(val, list) or not [x for x in val if isinstance(x, str) and x.strip()]:
                    errors.append("'design_principles' must be a non-empty list of strings")
            elif not isinstance(val, str) or not val.strip():
                errors.append(f"'{key}' must be a non-empty string")

        devices = cfg.get("target_devices")
        if "target_devices" in cfg and devices is not None:
            if not isinstance(devices, list) or not all(isinstance(x, str) and x.strip() for x in devices):
                errors.append("'target_devices' must be a list of non-empty strings when provided")

        for key in OPTIONAL_STRING_KEYS:
            if key not in cfg or cfg[key] is None:
                continue
            val = cfg[key]
            if not isinstance(val, str):
                errors.append(f"'{key}' must be a string or null when provided")
            elif key in _NON_EMPTY_OPTIONAL_KEYS and not val.strip():
                errors.append(f"'{key}' must be a non-empty string or null")
        return errors

    @classmethod
    def load(
        cls,
        config_path: str,
        *,
        exc_cls: type[Exception] = SystemExit,
        prefix: str = "Invalid or missing config",
        invalid_prefix: str = "Invalid config",
    ) -> dict[str, Any]:
        try:
            cfg = load_json(config_path)
        except (OSError, ValueError) as exc:
            raise exc_cls(f"{prefix} at {config_path}: {exc}") from exc
        errors = cls.validate(cfg)
        if errors:
            raise exc_cls(f"{invalid_prefix} at {config_path}: {'; '.join(errors)}")
        return cfg

    @classmethod
    def resolve_path_for_state(cls, state_path: str, stored_config_path: str | None) -> str | None:
        if not stored_config_path:
            return None
        if os.path.isabs(stored_config_path):
            return stored_config_path
        return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(state_path)), stored_config_path))

    @classmethod
    def build_payload(
        cls, *, app_name: str, platform: str, target_devices: str, hig_standard: str, principles: list[str],
        auditor_model: str | None, auditor_reasoning_effort: str | None, record_command: str | None,
        ui_test_command: str, full_test_command: str, static_check_command: str | None,
        deploy_command: str | None, ledger_path: str | None, ledger_target: str | None,
    ) -> dict[str, Any]:
        default_ledger = f"playtest-ledger-{slugify(ledger_target, 'target')}.md" if ledger_target else "playtest-ledger.md"
        clean_opt = lambda v: v.strip() if isinstance(v, str) and v.strip() else None
        return {
            "app_name": app_name, "platform": platform, "target_devices": _split_csv(target_devices),
            "hig_standard": hig_standard, "design_principles": [p for p in principles if p.strip()],
            "auditor_model": clean_opt(auditor_model), "auditor_reasoning_effort": clean_opt(auditor_reasoning_effort),
            "record_command": record_command, "ui_test_command": ui_test_command, "full_test_command": full_test_command,
            "static_check_command": static_check_command, "deploy_command": deploy_command,
            "ledger_path": ledger_path or default_ledger,
        }

    @classmethod
    def clear_pending_sessions(cls, config_path: str) -> list[str]:
        """Clear `config_pending` on any session `state.json` waiting on `config_path`."""
        cfg_abs = os.path.abspath(config_path)
        root = _find_auto_refine_root(cfg_abs)
        if root is None or not os.path.isdir(root):
            return []

        ptr_path = os.path.join(root, "active_session.json")
        ptr_state = ActiveSessionPointer.read(root, ptr_path)[0] if os.path.isfile(ptr_path) else None
        raw_candidates = [os.path.join(root, "state.json"), ptr_state or "", *ActiveSessionPointer.iter_run_state_paths(root)]
        candidates = list(dict.fromkeys(os.path.abspath(p) for p in raw_candidates if p and os.path.isfile(p)))

        cleared: list[str] = []
        for state_path in candidates:
            try:
                with locked_file(state_path):
                    state_data = load_json(state_path)
                    if not isinstance(state_data, dict) or not state_data.get("config_pending"):
                        continue
                    resolved_cfg = cls.resolve_path_for_state(state_path, state_data.get("config_path"))
                    if resolved_cfg and os.path.abspath(resolved_cfg) == cfg_abs:
                        state_data["config_pending"] = False
                        save_json(state_path, state_data)
                        cleared.append(state_path)
            except (OSError, ValueError):
                continue
        return cleared


class SessionPacer:
    """UTC-canonical evaluator for stop policies, deadline budgets, and behavior completion."""

    def __init__(self, state: dict[str, Any], *, session_dir: str | None = None) -> None:
        self.state = state
        self.session_dir = os.path.abspath(session_dir) if session_dir else None

    @classmethod
    def avg_round_sec(
        cls,
        history: list[dict[str, Any]],
        default_sec: float,
        created_at_iso: str | None = None,
        tz: ZoneInfo | None = None,
    ) -> float:
        """Compute moving-average round duration from explicit durations or recorded UTC timestamps."""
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
                created_utc = _parse_iso_utc(str(created_at_iso), zone)
                recorded_utcs = [_parse_iso_utc(str(e["recorded_at"]), zone) for e in history if e.get("recorded_at")]
                if recorded_utcs:
                    elapsed = (max(recorded_utcs) - created_utc).total_seconds()
                    if elapsed > 0.0:
                        return elapsed / len(history)
            except ValueError:
                pass
        return default_sec

    @classmethod
    def inspect_artifacts(cls, session_dir: str) -> dict[str, Any]:
        """Inspect `brief.json`, `behaviors.json`, `defects.json`, and `exploration_map.json` v2."""
        s_abs = os.path.abspath(session_dir)

        brief_path = os.path.join(s_abs, "brief.json")
        brief = _load_checked_json(brief_path, "brief.json") if os.path.isfile(brief_path) else None
        if isinstance(brief, dict):
            caps = brief.get("capabilities")
            if isinstance(caps, dict) and caps.get("ready") is False:
                reasons = "; ".join(str(r) for r in (caps.get("reasons") or [])) or "capability check failed"
                raise SessionIntegrityError(f"Capture capability gate failed: {reasons}")

        beh_path = os.path.join(s_abs, "behaviors.json")
        beh_summary = _load_checked_json(beh_path, "behaviors.json", summarize_behaviors) if os.path.isfile(beh_path) else None

        def_path = os.path.join(s_abs, "defects.json")
        def_summary = _load_checked_json(def_path, "defects.json", summarize_defects) if os.path.isfile(def_path) else None

        map_path = os.path.join(s_abs, "exploration_map.json")
        map_data = _load_checked_json(map_path, "exploration_map.json", load_map) if os.path.isfile(map_path) else None
        map_edge_summary: dict[str, int] | None = None
        if isinstance(map_data, dict):
            edges = [e for e in (map_data.get("edges") or []) if isinstance(e, dict)]
            map_edge_summary = {
                "total": len(edges),
                "passed": sum(1 for e in edges if e.get("status") == "passed"),
                "pending_or_active": sum(1 for e in edges if e.get("status") in ("pending", "in_progress")),
            }

        source = (brief or {}).get("source") or {}
        is_paired = bool(brief and not source.get("self_reference", False) and source.get("kind") == "prototype")
        return {
            "brief": brief,
            "is_paired": is_paired,
            "beh_summary": beh_summary,
            "def_summary": def_summary,
            "has_source_tracking": bool(is_paired or (beh_summary and beh_summary.get("total", 0) > 0)),
            "map_edge_summary": map_edge_summary,
        }

    def _evaluate_budget(
        self, *, mode: str, target_rounds: int | None, passed_rounds: int, wave_size: int,
        avg_round_sec: float, seconds_to_cutoff: float | None, estimated_additional: int | None,
    ) -> tuple[str, str, int]:
        if mode == "rounds":
            assert target_rounds is not None
            remaining = max(0, int(target_rounds) - passed_rounds)
            if remaining == 0:
                return ("wrap_up", f"target_rounds_reached ({passed_rounds}/{target_rounds})", 0)
            return ("continue", "within_budget", min(wave_size, remaining))

        if mode in ("until", "hybrid"):
            assert seconds_to_cutoff is not None
            if mode == "hybrid":
                assert target_rounds is not None
            met_target = mode == "hybrid" and passed_rounds >= int(target_rounds)

            if seconds_to_cutoff <= 0 or seconds_to_cutoff < avg_round_sec:
                expired = seconds_to_cutoff <= 0
                if mode == "until":
                    reason = "cutoff_reached" if expired else "insufficient_time_for_one_round"
                elif met_target:
                    reason = (
                        f"target_rounds_and_cutoff_reached ({passed_rounds}/{target_rounds})"
                        if expired else "target_rounds_met_insufficient_time_for_more"
                    )
                else:
                    reason = (
                        f"cutoff_reached_before_target ({passed_rounds}/{target_rounds})"
                        if expired else f"insufficient_time_before_target ({passed_rounds}/{target_rounds})"
                    )
                return ("wrap_up", reason, 0)

            cap = max(1, estimated_additional or 1)
            if mode == "until":
                return ("continue", "within_budget", min(wave_size, cap))
            if met_target:
                return ("continue", "extending_until_cutoff", min(wave_size, cap))
            return ("continue", "within_budget", min(wave_size, int(target_rounds) - passed_rounds, cap))

        raise ValueError(f"Unsupported mode: {mode}")

    def _apply_completion_gate(
        self, *, action: str, reason: str, recommended_wave_size: int, mode: str, wave_size: int
    ) -> tuple[str, str, int, dict[str, Any]]:
        if not self.session_dir:
            return (action, reason, recommended_wave_size, {})

        artifacts = self.inspect_artifacts(self.session_dir)
        beh, df, is_paired = artifacts["beh_summary"], artifacts["def_summary"], artifacts["is_paired"]
        allow_zero = bool(self.state.get("incremental_zero_behavior_delta"))
        open_defects = int((df or {}).get("open_count") or 0)

        if not artifacts["has_source_tracking"]:
            return (action, reason, recommended_wave_size, {"open_defects": open_defects} if open_defects > 0 else {})

        tot = int(beh["total"]) if beh else 0
        impl = int(beh["implemented_count"]) if beh else 0
        rem = int(beh["remaining_count"]) if beh else 0
        beh_ready = allow_zero if (is_paired and tot == 0) else (bool(beh and beh["all_implemented"]) if tot > 0 else True)

        if beh_ready and open_defects == 0:
            completion_status = "complete" if action == "wrap_up" else "in_progress"
        elif action == "wrap_up" and mode == "rounds":
            action, completion_status = "continue", "in_progress"
            if is_paired and tot == 0 and not allow_zero:
                reason = "behaviors_not_recorded_yet"
            elif not beh_ready:
                reason = f"behaviors_incomplete ({impl}/{tot} implemented)"
            else:
                reason = f"open_defects_remaining ({open_defects})"
            recommended_wave_size = min(wave_size, max(1, rem or open_defects or 1))
        else:
            completion_status = "incomplete" if action == "wrap_up" else "in_progress"

        extra: dict[str, Any] = {
            "completion_status": completion_status,
            "behaviors_implemented": impl,
            "behaviors_total": tot,
            "behaviors_remaining": rem,
            "open_defects": open_defects,
        }
        if beh and not beh_ready and completion_status == "incomplete":
            extra["missing_behaviors"] = beh["missing_behaviors"]
        return (action, reason, recommended_wave_size, extra)

    def evaluate(self, *, now_override: str | None = None, for_wave: bool = False) -> dict[str, Any]:
        """Evaluate stop policy, deadline budget, capability gates, and behavior completion."""
        tz, now = _state_tz_now(self.state, now_override)
        now_utc = now.astimezone(dt.timezone.utc)

        mode = self.state["mode"]
        target_rounds = self.state.get("target_rounds")
        wave_size = int(self.state.get("wave_size") or 5)
        history = self.state.get("rounds", [])
        passed_rounds = sum(1 for r in history if r.get("status") == "pass")
        avg_sec = self.avg_round_sec(
            history, float(self.state.get("default_round_sec") or 180.0),
            created_at_iso=self.state.get("created_at"), tz=tz,
        )

        deadline_iso, cutoff_iso = self.state.get("deadline"), self.state.get("cutoff")
        cutoff_utc = _parse_iso_utc(str(cutoff_iso), tz) if cutoff_iso else None
        seconds_to_cutoff = (cutoff_utc - now_utc).total_seconds() if cutoff_utc is not None else None
        estimated_additional = max(0, int(seconds_to_cutoff // max(30.0, avg_sec))) if seconds_to_cutoff is not None else None

        action, reason, rec_wave = self._evaluate_budget(
            mode=mode, target_rounds=target_rounds, passed_rounds=passed_rounds, wave_size=wave_size,
            avg_round_sec=avg_sec, seconds_to_cutoff=seconds_to_cutoff, estimated_additional=estimated_additional,
        )
        action, reason, rec_wave, extra = self._apply_completion_gate(
            action=action, reason=reason, recommended_wave_size=rec_wave, mode=mode, wave_size=wave_size,
        )
        if not for_wave and action == "continue":
            rec_wave = 1

        return {
            "action": action, "reason": reason, "mode": mode, "timezone": str(tz), "now": now.isoformat(),
            "deadline": deadline_iso, "cutoff": cutoff_iso, "passed_rounds": passed_rounds, "target_rounds": target_rounds,
            "banked_waves": len(self.state.get("waves", [])),
            "seconds_to_cutoff": round(seconds_to_cutoff, 1) if seconds_to_cutoff is not None else None,
            "avg_round_sec": round(avg_sec, 1), "estimated_additional_rounds": estimated_additional,
            "recommended_wave_size": rec_wave, **extra,
        }

    @classmethod
    def evaluate_completion(cls, session_dir: str, now_override: str | None = None) -> dict[str, Any]:
        """Evaluate session completion status for report rendering and finalizers."""
        s_abs = os.path.abspath(session_dir)
        state_path = os.path.join(s_abs, "state.json")
        if os.path.isfile(state_path):
            ev = cls(load_json(state_path), session_dir=s_abs).evaluate(now_override=now_override, for_wave=True)
            status = ev.get("completion_status") or ("complete" if ev["action"] == "wrap_up" else "in_progress")
            return {"completion_status": status, "evaluation": ev}

        artifacts = cls.inspect_artifacts(s_abs)
        beh, df = artifacts["beh_summary"], artifacts["def_summary"]
        if artifacts["is_paired"] and (not beh or beh.get("total", 0) == 0):
            return {"completion_status": "in_progress", "evaluation": None}
        if (beh and not beh["all_implemented"]) or (df and int(df.get("open_count") or 0) > 0):
            return {"completion_status": "incomplete", "evaluation": None}
        return {"completion_status": "complete", "evaluation": None}


class SessionController:
    """Manages session bootstrap, round/wave recording, and deadline extensions for one `state.json`."""

    def __init__(self, state_path: str) -> None:
        self.state_path = os.path.abspath(state_path)
        self.session_dir = os.path.dirname(self.state_path)

    @classmethod
    def validate_policy_args(cls, args: argparse.Namespace) -> tuple[ZoneInfo, dt.datetime]:
        tz = ZoneInfo(args.tz)
        now = resolve_now(args.now, tz)
        checks = (
            (args.mode in ("until", "hybrid") and not args.until, "--until is required for modes 'until' and 'hybrid'"),
            (args.mode in ("rounds", "hybrid") and args.rounds is None, "--rounds is required for modes 'rounds' and 'hybrid'"),
            (args.rounds is not None and args.rounds <= 0, "--rounds must be a positive integer"),
            (args.wave_size <= 0, "--wave-size must be a positive integer"),
            (args.buffer_minutes < 0, "--buffer-minutes must be >= 0"),
            (args.default_round_sec <= 0, "--default-round-sec must be > 0"),
        )
        for is_invalid, message in checks:
            if is_invalid:
                raise SystemExit(message)
        return tz, now

    @classmethod
    def build_initial_state(
        cls, args: argparse.Namespace, state_path: str, *, allow_pending_config: bool = False
    ) -> tuple[dict[str, Any], dt.datetime]:
        tz, now = cls.validate_policy_args(args)
        config_pending = bool(args.config and allow_pending_config and not os.path.isfile(args.config))
        if args.config and not config_pending:
            ProjectConfig.load(args.config)

        config_path = (
            os.path.relpath(os.path.abspath(args.config), os.path.dirname(os.path.abspath(state_path)))
            if args.config else None
        )
        deadline_utc = parse_clock_or_iso(args.until, tz, now).astimezone(dt.timezone.utc) if args.until else None
        cutoff_utc = (deadline_utc - dt.timedelta(minutes=args.buffer_minutes)) if deadline_utc is not None else None
        deadline_dt = deadline_utc.astimezone(tz) if deadline_utc is not None else None
        cutoff_dt = cutoff_utc.astimezone(tz) if cutoff_utc is not None else None

        state: dict[str, Any] = {
            "version": 2, "config_path": config_path, "config_pending": config_pending, "mode": args.mode,
            "timezone": args.tz, "created_at": now.isoformat(), "target_rounds": args.rounds, "wave_size": args.wave_size,
            "buffer_minutes": args.buffer_minutes if deadline_dt else 0, "default_round_sec": args.default_round_sec,
            "deadline": deadline_dt.isoformat() if deadline_dt else None,
            "cutoff": cutoff_dt.isoformat() if cutoff_dt else None, "waves": [], "rounds": [],
        }
        return state, now

    @classmethod
    def bootstrap(cls, args: argparse.Namespace) -> dict[str, Any]:
        cls.validate_policy_args(args)
        raw_src = getattr(args, "source_path", None) or []
        src_paths = [raw_src] if isinstance(raw_src, str) else [str(p) for p in raw_src if str(p).strip()]
        for sp in src_paths:
            if not sp.startswith(("http://", "https://")) and not os.path.exists(sp):
                raise SystemExit(f"Source artifact not found at {sp}")

        cfg: dict[str, Any] = {}
        allow_pending = bool(getattr(args, "allow_pending_config", False))
        if allow_pending and not os.path.isfile(args.config):
            if not args.product.strip() or not args.platform.strip():
                raise SystemExit("--allow-pending-config requires explicit --product and --platform flags.")
        else:
            cfg = ProjectConfig.load(args.config)

        product = args.product.strip() or str(cfg.get("app_name") or "")
        platform = args.platform.strip() or str(cfg.get("platform") or "")
        target_name = str(getattr(args, "target", None) or "").strip() or product
        project_path = os.path.abspath(str(getattr(args, "project_path", None) or os.getcwd()))
        devices = cfg.get("target_devices") or []
        device = args.device.strip() or (str(devices[0]) if isinstance(devices, list) and devices else "")

        manifest = allocate_session_and_run(
            runs_root=args.runs_root, task=args.task, product=product,
            platform=platform, tz_name=args.tz, device=device,
        )
        session_dir = os.path.abspath(manifest["session_dir"])
        state_path = os.path.join(session_dir, "state.json")

        try:
            state, now = cls.build_initial_state(args, state_path, allow_pending_config=allow_pending)
            ensure_auto_refine_gitignore(state_path)

            map_path = os.path.join(session_dir, "exploration_map.json")
            defects_path = os.path.join(session_dir, "defects.json")
            brief_path = os.path.join(session_dir, "brief.json")
            init_exploration_map(map_path)
            init_defects_file(defects_path)

            src_kind = getattr(args, "source_kind", None) or ("prototype" if src_paths else "product")
            brief_obj = init_or_update_brief(
                brief_path, source_kind=src_kind, source_paths=src_paths or None, self_reference=not src_paths,
                instructions=getattr(args, "instruction", None) or [], destination_name=product,
                project_path=project_path, destination_target=target_name,
                destination_platform=platform, destination_version=getattr(args, "target_version", None),
            )

            local_paths = [p for p in src_paths if not p.startswith(("http://", "https://"))]
            if local_paths:
                lock_meta = lock_source_artifact(
                    session_dir=session_dir, source_path=local_paths, kind=src_kind, self_reference=False,
                )
                for key in ("locked_path", "entry_path", "sha256", "locked_at"):
                    brief_obj["source"][key] = lock_meta[key]
                save_json(brief_path, brief_obj)

            baseline_path = resolve_baseline_path(project_path, target_name, platform)
            inc_scope = compute_incremental_scope(baseline_path, brief_obj)
            has_pending_beh = any(item.get("kind") == "behavior" for item in inc_scope["pending_items"])
            if inc_scope["has_baseline"] and not inc_scope["source_changed"] and not has_pending_beh:
                state["incremental_zero_behavior_delta"] = True

            save_json(state_path, state)
            baseline_ref = (
                os.path.relpath(baseline_path, project_path).replace(os.sep, "/")
                if os.path.isdir(project_path) else baseline_path
            )
            manifest_payload = write_session_manifest(session_dir, baseline_ref=baseline_ref)
        except Exception:
            shutil.rmtree(session_dir, ignore_errors=True)
            raise

        ActiveSessionPointer.write(state_path, now.isoformat())
        evaluation = SessionPacer(state, session_dir=session_dir).evaluate(now_override=args.now, for_wave=True)
        return {
            "session_id": str(manifest["session_id"]), "session_dir": session_dir,
            "run_dir": os.path.abspath(manifest["run_dir"]), "state_path": state_path,
            "manifest_path": os.path.join(session_dir, "manifest.json"), "manifest": manifest_payload,
            "config_path": os.path.abspath(args.config),
            "config_pending": allow_pending and not os.path.isfile(args.config),
            "exploration_map_path": map_path, "defects_path": defects_path, "brief_path": brief_path,
            "baseline_path": baseline_path, "incremental_scope": inc_scope, "evaluation": evaluation,
        }

    def _ensure_config_ready(self, state: dict[str, Any]) -> None:
        if not state.get("config_pending"):
            return
        resolved_cfg = ProjectConfig.resolve_path_for_state(self.state_path, state.get("config_path"))
        if resolved_cfg and os.path.isfile(resolved_cfg):
            ProjectConfig.load(
                resolved_cfg, exc_cls=SessionIntegrityError,
                prefix="Invalid pending config", invalid_prefix="Invalid pending config",
            )
            state["config_pending"] = False
            return
        raise SessionIntegrityError(
            f"Project config is still pending at '{resolved_cfg or state.get('config_path')}'; "
            "run refine_controller.py init-config before starting or recording rounds or waves."
        )

    def start_round(self, args: argparse.Namespace) -> dict[str, Any]:
        with locked_file(self.state_path):
            state = load_json(self.state_path)
            self._ensure_config_ready(state)
            _, now = _state_tz_now(state, args.now)

            round_entry: dict[str, Any] = {"round_id": args.round_id, "wave": args.wave, "started_at": now.isoformat()}
            for field in ("edge_id", "run_dir"):
                cleaned = _clean_optional_id(getattr(args, field, None))
                if cleaned:
                    round_entry[field] = cleaned

            state.setdefault("active_rounds", {})[args.round_id] = round_entry
            save_json(self.state_path, state)
        return {"state_path": self.state_path, **round_entry}

    def _resolve_round_duration(
        self, explicit_dur: float | None, active_entry: dict[str, Any] | None, tz: ZoneInfo, now: dt.datetime
    ) -> float | None:
        if explicit_dur is not None:
            return explicit_dur
        if not isinstance(active_entry, dict) or not active_entry.get("started_at"):
            return None
        try:
            started_utc = _parse_iso_utc(str(active_entry["started_at"]), tz)
            elapsed = (now.astimezone(dt.timezone.utc) - started_utc).total_seconds()
            return round(elapsed, 2) if elapsed > 0.0 else None
        except ValueError:
            return None

    def record_round(self, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
        audited_frames = _split_csv(args.audited_frames)
        if getattr(args, "validate_audited_frames", False):
            missing = [
                f for f in audited_frames
                if not any(os.path.isfile(c) for c in (f, os.path.join(self.session_dir, f), os.path.abspath(f)))
            ]
            if missing:
                return (2, {"valid": False, "missing_audited_frames": missing})

        map_path = os.path.join(self.session_dir, "exploration_map.json")
        with locked_file(self.state_path):
            state = load_json(self.state_path)
            self._ensure_config_ready(state)
            tz, now = _state_tz_now(state, args.now)

            rounds: list[dict[str, Any]] = state.setdefault("rounds", [])
            active_rounds = state.get("active_rounds")
            active_peek = active_rounds.get(args.round_id) if isinstance(active_rounds, dict) else None
            prev = next((r for r in rounds if r.get("round_id") == args.round_id), None) or {}

            def pick_field(field: str) -> str:
                cleaned = _clean_optional_id(getattr(args, field, None))
                if cleaned:
                    return cleaned
                return _clean_optional_id((active_peek or {}).get(field)) or _clean_optional_id(prev.get(field))

            resolved_edge_id = pick_field("edge_id")
            if resolved_edge_id and os.path.isfile(map_path):
                map_data = _load_checked_json(map_path, "exploration_map.json", load_map)
                registered_edges = {
                    str(e.get("id") or "") for e in (map_data.get("edges") or []) if isinstance(e, dict) and e.get("id")
                }
                if resolved_edge_id not in registered_edges:
                    raise SessionIntegrityError(
                        f"Cannot record round '{args.round_id}': edge_id '{resolved_edge_id}' is not registered in {map_path}."
                    )

            active_entry = active_rounds.pop(args.round_id, None) if isinstance(active_rounds, dict) else None
            resolved_dur = self._resolve_round_duration(args.duration_sec, active_entry, tz, now)

            attempts = (int(prev.get("attempts") or 1) + 1) if prev else 1
            prev_total = prev.get("total_duration_sec")
            if prev_total is None:
                prev_total = prev.get("duration_sec")

            if prev and resolved_dur is not None:
                total_dur: float | None = float(prev_total or 0.0) + float(resolved_dur)
            elif resolved_dur is not None:
                total_dur = float(resolved_dur)
            elif prev_total is not None:
                total_dur = float(prev_total)
            else:
                total_dur = None

            defect_ids = _split_csv(getattr(args, "defect_ids", ""))
            if not defect_ids and isinstance(prev.get("defect_ids"), list):
                defect_ids = [str(d).strip() for d in prev["defect_ids"] if str(d).strip()]

            entry: dict[str, Any] = {
                "round_id": args.round_id, "wave": args.wave, "status": args.status, "attempts": attempts,
                "duration_sec": resolved_dur, "total_duration_sec": total_dur,
                "audited_frames": audited_frames, "notes": args.notes, "recorded_at": now.isoformat(),
            }
            if resolved_edge_id:
                entry["edge_id"] = resolved_edge_id
            resolved_run_dir = pick_field("run_dir")
            if resolved_run_dir:
                entry["run_dir"] = resolved_run_dir
            if defect_ids:
                entry["defect_ids"] = defect_ids

            _upsert_by_key(rounds, "round_id", args.round_id, entry)
            save_json(self.state_path, state)
            write_session_manifest(self.session_dir)

        return (0, SessionPacer(state, session_dir=self.session_dir).evaluate(now_override=args.now, for_wave=True))

    def record_wave(self, args: argparse.Namespace) -> dict[str, Any]:
        with locked_file(self.state_path):
            state = load_json(self.state_path)
            self._ensure_config_ready(state)
            _, now = _state_tz_now(state, args.now)
            wave_entry = {
                "wave": args.wave, "commit": args.commit, "rounds": _split_csv(args.rounds),
                "notes": args.notes, "banked_at": now.isoformat(),
            }
            _upsert_by_key(state.setdefault("waves", []), "wave", args.wave, wave_entry)
            save_json(self.state_path, state)
            write_session_manifest(self.session_dir)
        return SessionPacer(state, session_dir=self.session_dir).evaluate(now_override=args.now, for_wave=True)

    def _extend_deadline(
        self, state: dict[str, Any], args: argparse.Namespace, tz: ZoneInfo,
        now: dt.datetime, buf_min: int, explicit_mode: str | None,
    ) -> None:
        if explicit_mode == "rounds":
            raise SystemExit("Cannot pass --mode rounds while extending --until or --hours.")

        old_iso = state.get("deadline")
        old_utc = _parse_iso_utc(str(old_iso), tz) if old_iso else None
        if args.until:
            new_utc = parse_clock_or_iso(args.until, tz, now).astimezone(dt.timezone.utc)
            new_deadline = new_utc.astimezone(tz)
            if old_utc is not None and new_utc < old_utc:
                raise SystemExit(
                    f"Refusing to shrink existing deadline ({old_iso}) to earlier time ({new_deadline.isoformat()})."
                )
        else:
            if float(args.hours) <= 0:
                raise SystemExit("--hours must be > 0")
            now_utc = now.astimezone(dt.timezone.utc)
            anchor_utc = old_utc if (old_utc is not None and old_utc >= now_utc) else now_utc
            new_utc = anchor_utc + dt.timedelta(seconds=round(float(args.hours) * 3600.0))
            new_deadline = new_utc.astimezone(tz)

        state["deadline"] = new_deadline.isoformat()
        state["cutoff"] = (new_utc - dt.timedelta(minutes=buf_min)).astimezone(tz).isoformat()
        state["buffer_minutes"] = buf_min
        if explicit_mode is None and state.get("mode") == "rounds":
            state["mode"] = "hybrid"

    def _extend_rounds(self, state: dict[str, Any], args: argparse.Namespace, explicit_mode: str | None) -> None:
        if explicit_mode == "until":
            raise SystemExit("Cannot pass --mode until while extending --add-rounds.")
        if int(args.add_rounds) <= 0:
            raise SystemExit("--add-rounds must be a positive integer")
        passed = sum(1 for r in (state.get("rounds") or []) if r.get("status") == "pass")
        prev_target = state.get("target_rounds")
        base_rounds = max(int(prev_target), passed) if prev_target is not None else passed
        state["target_rounds"] = base_rounds + int(args.add_rounds)
        if explicit_mode is None and state.get("mode") == "until":
            state["mode"] = "hybrid"

    def _apply_explicit_mode(self, state: dict[str, Any], explicit_mode: str) -> None:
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

    def extend(self, args: argparse.Namespace) -> dict[str, Any]:
        explicit_mode = getattr(args, "mode", None)
        if not args.until and args.hours is None and args.add_rounds is None and not explicit_mode:
            raise SystemExit("extend requires at least one of --until, --hours, --add-rounds, or --mode")

        with locked_file(self.state_path):
            state = load_json(self.state_path)
            prev_mode = str(state.get("mode") or "rounds")
            tz, now = _state_tz_now(state, args.now)

            stored_buf = state.get("buffer_minutes")
            buf_min = args.buffer_minutes if args.buffer_minutes is not None else (int(stored_buf) if stored_buf is not None else 20)
            if buf_min < 0:
                raise SystemExit("--buffer-minutes must be >= 0")

            if args.until or args.hours is not None:
                self._extend_deadline(state, args, tz, now, buf_min, explicit_mode)
            if args.add_rounds is not None:
                self._extend_rounds(state, args, explicit_mode)
            if explicit_mode is not None:
                self._apply_explicit_mode(state, explicit_mode)

            mode_changed = state.get("mode") != prev_mode
            if mode_changed:
                state.setdefault("mode_transitions", []).append(
                    {"from_mode": prev_mode, "to_mode": state["mode"], "changed_at": now.isoformat()}
                )
            save_json(self.state_path, state)

        evaluation = SessionPacer(state, session_dir=self.session_dir).evaluate(now_override=args.now, for_wave=True)
        evaluation["previous_mode"] = prev_mode
        evaluation["mode_changed"] = mode_changed
        return evaluation


# ---------------------------------------------------------------------------
# Module-level compatibility facades
# ---------------------------------------------------------------------------

write_active_session_pointer = ActiveSessionPointer.write
resolve_active_session_state_path = ActiveSessionPointer.resolve_state_path
resolve_config_path_for_status = ProjectConfig.resolve_path_for_state
clear_pending_config_for_sessions = ProjectConfig.clear_pending_sessions
validate_config_dict = ProjectConfig.validate
init_config_payload = ProjectConfig.build_payload
compute_avg_round_sec = SessionPacer.avg_round_sec
inspect_session_artifacts = SessionPacer.inspect_artifacts
evaluate_session_completion = SessionPacer.evaluate_completion
validate_policy_args = SessionController.validate_policy_args
build_initial_state = SessionController.build_initial_state
bootstrap_session_state = SessionController.bootstrap


def evaluate_state(
    state: dict[str, Any], now_override: str | None = None, for_wave: bool = False, session_dir: str | None = None
) -> dict[str, Any]:
    return SessionPacer(state, session_dir=session_dir).evaluate(now_override=now_override, for_wave=for_wave)


def start_round_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    return SessionController(state_path).start_round(args)


def record_round_state(state_path: str, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    return SessionController(state_path).record_round(args)


def record_wave_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    return SessionController(state_path).record_wave(args)


def extend_session_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    return SessionController(state_path).extend(args)
