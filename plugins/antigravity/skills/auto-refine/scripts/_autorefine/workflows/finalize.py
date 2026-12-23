"""Finalize a session: evaluate completion, build report, bank committed baseline, refresh manifest, and optionally serve."""

from __future__ import annotations

import os
from typing import Any

from _autorefine.common import load_json, locked_file, save_json
from _autorefine.ledger import summarize_behaviors, summarize_defects
from _autorefine.map import summarize_map, validate_map
from _autorefine.report import build_report, ensure_server
from _autorefine.session import (
    bank_baseline,
    evaluate_state,
    write_active_session_pointer,
    write_session_manifest,
)


class InvalidMapError(ValueError):
    """Raised when `exploration_map.json` fails validation, so the session cannot be finalized."""

    def __init__(self, validation: dict[str, Any]) -> None:
        super().__init__("exploration_map.json failed validation")
        self.validation = validation


def finalize_session(
    state_path: str,
    *,
    now: str | None,
    serve: bool,
    host: str,
    port: int,
) -> dict[str, Any]:
    """Return the finalize summary for the session that owns `state_path`."""
    state = load_json(state_path)
    session_dir = os.path.dirname(os.path.abspath(state_path))
    session_id = os.path.basename(session_dir)
    runs_root = os.path.dirname(session_dir)
    map_path = os.path.join(session_dir, "exploration_map.json")
    evaluation = evaluate_state(state, now, for_wave=True, session_dir=session_dir)

    report_payload: dict[str, Any] | None = None
    map_summary: dict[str, Any] | None = None
    if os.path.isfile(map_path):
        validation = validate_map(map_path)
        if not validation.get("valid"):
            raise InvalidMapError(validation)
        report_payload = build_report(session_dir)
        map_summary = summarize_map(map_path)

    server_payload = (
        ensure_server(runs_root, host=host, port=port, session_id=session_id)
        if serve and report_payload is not None
        else None
    )
    behaviors_path = os.path.join(session_dir, "behaviors.json")
    behavior_summary = summarize_behaviors(behaviors_path) if os.path.isfile(behaviors_path) else None
    defects_path = os.path.join(session_dir, "defects.json")
    defect_summary = summarize_defects(defects_path) if os.path.isfile(defects_path) else None

    completion_status = evaluation.get("completion_status") or (
        "complete" if evaluation["action"] == "wrap_up" else "in_progress"
    )
    finalized_at = str(evaluation.get("now") or "")
    with locked_file(state_path):
        latest_state = load_json(state_path)
        latest_state["finalized_at"] = finalized_at
        latest_state["final_completion_status"] = completion_status
        save_json(state_path, latest_state)
        state = latest_state

    baseline_payload: dict[str, Any] | None = None
    brief_path = os.path.join(session_dir, "brief.json")
    if os.path.isfile(brief_path):
        brief = load_json(brief_path)
        dest = brief.get("destination") or {}
        if dest.get("project_path") and (dest.get("target") or dest.get("name")) and dest.get("platform"):
            baseline_payload = bank_baseline(
                session_dir,
                brief,
                completed=(completion_status == "complete"),
            )
            proj = str(dest["project_path"])
            b_path = baseline_payload["baseline_path"]
            b_ref = os.path.relpath(b_path, proj).replace(os.sep, "/") if os.path.isdir(proj) else b_path
            write_session_manifest(session_dir, baseline_ref=b_ref)
        else:
            write_session_manifest(session_dir)
    else:
        write_session_manifest(session_dir)

    auto_refine_dir = os.path.dirname(runs_root)
    ptr_path = os.path.join(auto_refine_dir, "active_session.json")
    if os.path.isfile(ptr_path):
        try:
            ptr_data = load_json(ptr_path)
            raw_sp = ptr_data.get("state_path") if isinstance(ptr_data, dict) else None
            if isinstance(raw_sp, str) and raw_sp.strip():
                resolved_ptr = os.path.abspath(
                    raw_sp if os.path.isabs(raw_sp) else os.path.join(auto_refine_dir, raw_sp)
                )
                if resolved_ptr == os.path.abspath(state_path):
                    write_active_session_pointer(state_path, finalized_at, finalized=True)
        except (OSError, ValueError):
            pass

    summary: dict[str, Any] = {
        "session_id": session_id,
        "session_dir": session_dir,
        "finalized_at": finalized_at,
        "completion_status": completion_status,
        "evaluation": evaluation,
        "waves": state.get("waves", []),
        "rounds": state.get("rounds", []),
        "exploration_summary": map_summary,
        "report": report_payload,
        "server": server_payload,
    }
    if behavior_summary is not None:
        summary["behavior_summary"] = behavior_summary
    if defect_summary is not None:
        summary["defect_summary"] = defect_summary
    if baseline_payload is not None:
        summary["baseline"] = {"baseline_path": baseline_payload["baseline_path"], "completed": baseline_payload["completed"]}
    return summary
