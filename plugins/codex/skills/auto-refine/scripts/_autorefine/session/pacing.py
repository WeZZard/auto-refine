"""Single authoritative session stop-policy, pacing, and completion evaluator."""

from __future__ import annotations

import datetime as dt
import os
from typing import Any
from zoneinfo import ZoneInfo

from _autorefine.common import load_json, parse_clock_or_iso, resolve_now
from _autorefine.ledger import summarize_behaviors, summarize_defects
from _autorefine.map import load_map
from _autorefine.session.config_schema import SessionIntegrityError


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
