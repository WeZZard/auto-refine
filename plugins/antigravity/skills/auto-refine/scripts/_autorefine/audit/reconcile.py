"""Fail-closed two-judge reconciliation with structured JSON annotations and `capture_mismatch` routing."""

from __future__ import annotations

import json
import os
import re
from typing import Any

from _autorefine.common import load_json
from _autorefine.ledger import record_behavior_verdict
from _autorefine.map import aggregate_pair_verdict_onto_map
from _autorefine.map import normalize_annotations

EXIT_REJUDGE_ONCE = 11
EXIT_RECAPTURE_REQUIRED = 14

FRAME_CITATION_RE = re.compile(r"(?:app_\d+|source_\d+|frame_\d+|before\.png|settled\.png|\.[pP][nN][gG]\b)")


def parse_structured_judge_input(
    raw_json_or_path: str | None,
    behavior_id: str,
    judge_label: str,
) -> tuple[str, str, list[dict[str, Any]]] | None:
    """Parse `--judgeN-json` (inline JSON or file path) into `(verdict, note, normalized_annotations)`."""
    if raw_json_or_path is None or not str(raw_json_or_path).strip():
        return None
    raw = str(raw_json_or_path).strip()
    if os.path.isfile(raw):
        with open(raw, "r", encoding="utf-8") as fh:
            parsed = json.load(fh)
    else:
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{judge_label} JSON payload is neither a valid file nor valid JSON: {exc}") from exc

    candidates: list[dict[str, Any]] = []
    if isinstance(parsed, dict):
        if isinstance(parsed.get("verdicts"), list):
            candidates = [x for x in parsed["verdicts"] if isinstance(x, dict)]
        else:
            candidates = [parsed]
    elif isinstance(parsed, list):
        candidates = [x for x in parsed if isinstance(x, dict)]
    else:
        raise ValueError(f"{judge_label} JSON payload must be an object or array of verdict objects.")

    chosen: dict[str, Any] | None = None
    for item in candidates:
        bid = str(item.get("behavior_id") or "").strip()
        if bid == behavior_id:
            chosen = item
            break
    if chosen is None and len(candidates) == 1 and not str(candidates[0].get("behavior_id") or "").strip():
        chosen = candidates[0]
    if chosen is None:
        raise ValueError(f"{judge_label} JSON payload does not contain an entry for behavior_id '{behavior_id}'.")

    verdict = str(chosen.get("verdict") or "").strip()
    note = str(chosen.get("note") or "").strip()
    raw_anns = chosen.get("annotations")
    anns = normalize_annotations(raw_anns) if isinstance(raw_anns, list) else []
    return (verdict, note, anns)


def _validate_judge_note(note: str, judge_label: str) -> str:
    cleaned = (note or "").strip()
    if not cleaned:
        raise ValueError(f"{judge_label} requires a non-empty evidence note citing inspected frames.")
    if not FRAME_CITATION_RE.search(cleaned):
        raise ValueError(
            f"{judge_label} note must cite concrete frame filenames or frame tokens (e.g. 'app_00', 'source_00', '*.png')."
        )
    return cleaned


def _norm_primary_verdict(v: str) -> str:
    low = (v or "").strip().lower()
    mapping = {
        "matches": "implemented",
        "pass": "implemented",
        "differs": "missing",
        "fail": "missing",
        "frame_mismatch": "capture_mismatch",
        "frame mismatch": "capture_mismatch",
    }
    normed = mapping.get(low, low)
    if normed not in ("implemented", "missing", "capture_mismatch"):
        raise ValueError(
            f"Primary judge verdict '{v}' must be 'implemented', 'missing', or 'capture_mismatch'."
        )
    return normed


def _norm_tiebreaker_verdict(v: str) -> str:
    low = (v or "").strip().lower()
    mapping = {
        "matches": "implemented",
        "pass": "implemented",
        "differs": "missing",
        "fail": "missing",
        "inconclusive": "unresolved",
        "frame_mismatch": "capture_mismatch",
        "frame mismatch": "capture_mismatch",
    }
    normed = mapping.get(low, low)
    if normed not in ("implemented", "missing", "unresolved", "capture_mismatch"):
        raise ValueError(
            f"Tiebreaker verdict '{v}' must be 'implemented', 'missing', 'inconclusive', or 'capture_mismatch'."
        )
    return normed


def reconcile_two_judges(
    *,
    behaviors_path: str,
    behavior_id: str,
    judge1_verdict: str | None = None,
    judge2_verdict: str | None = None,
    judge1_note: str = "",
    judge2_note: str = "",
    judge1_json: str | None = None,
    judge2_json: str | None = None,
    tiebreaker_verdict: str | None = None,
    tiebreaker_note: str = "",
    tiebreaker_json: str | None = None,
    map_path: str | None = None,
    jobs_root: str | None = None,
) -> dict[str, Any]:
    """Fail-closed reconciliation of two independent blind judge verdicts for `behavior_id`."""
    if not os.path.isfile(behaviors_path):
        raise FileNotFoundError(f"behaviors.json not found at {behaviors_path}")

    j1_parsed = parse_structured_judge_input(judge1_json, behavior_id, "Judge #1")
    j2_parsed = parse_structured_judge_input(judge2_json, behavior_id, "Judge #2")
    tb_parsed = parse_structured_judge_input(tiebreaker_json, behavior_id, "Tiebreaker Judge")

    eff_j1_v = j1_parsed[0] if j1_parsed is not None else (judge1_verdict or "")
    eff_j1_n = j1_parsed[1] if j1_parsed is not None else judge1_note
    anns_1 = j1_parsed[2] if j1_parsed is not None else []

    eff_j2_v = j2_parsed[0] if j2_parsed is not None else (judge2_verdict or "")
    eff_j2_n = j2_parsed[1] if j2_parsed is not None else judge2_note
    anns_2 = j2_parsed[2] if j2_parsed is not None else []

    eff_tb_v = tb_parsed[0] if tb_parsed is not None else tiebreaker_verdict
    eff_tb_n = tb_parsed[1] if tb_parsed is not None else tiebreaker_note
    anns_tb = tb_parsed[2] if tb_parsed is not None else []

    if not eff_j1_v.strip() or not eff_j2_v.strip():
        raise ValueError("Both Judge #1 and Judge #2 verdicts are required (via --judgeN-json or --judgeN-verdict).")

    session_dir = os.path.dirname(os.path.abspath(behaviors_path))
    resolved_jobs_root = os.path.abspath(jobs_root or os.path.join(session_dir, "pair_jobs"))
    internal_plan_path = os.path.join(resolved_jobs_root, "internal_plan.json")
    if not os.path.isfile(internal_plan_path):
        raise ValueError(
            f"Cannot reconcile '{behavior_id}': no prepared pair_audit_jobs plan found at '{internal_plan_path}'."
        )
    internal_plan = load_json(internal_plan_path)
    job_meta = (internal_plan.get("behaviors") or {}).get(behavior_id)
    if not isinstance(job_meta, dict):
        raise ValueError(
            f"Cannot reconcile '{behavior_id}': behavior was not staged in the active pair_audit_jobs plan."
        )
    if job_meta.get("phase") != "ready_for_judges":
        raise ValueError(
            f"Cannot reconcile '{behavior_id}': judge prompts were not emitted yet "
            "(record blind app observation first, then re-run pair_audit_jobs.py prepare)."
        )

    b_data = load_json(behaviors_path)
    target_beh = next(
        (item for item in (b_data.get("behaviors") or []) if isinstance(item, dict) and item.get("behavior_id") == behavior_id),
        None,
    )
    if target_beh is None:
        raise KeyError(f"Unknown behavior_id '{behavior_id}' in {behaviors_path}")

    app_obs = target_beh.get("app_observation")
    if not isinstance(app_obs, dict) or not str(app_obs.get("then_app") or "").strip():
        raise ValueError(f"Cannot reconcile '{behavior_id}': blind app observation is missing.")

    v1 = _norm_primary_verdict(eff_j1_v)
    v2 = _norm_primary_verdict(eff_j2_v)
    n1 = _validate_judge_note(eff_j1_n, "Judge #1")
    n2 = _validate_judge_note(eff_j2_n, "Judge #2")

    attempt_token = str(job_meta["attempt_token"])
    prev_review = dict(target_beh.get("review_state") or {})
    judges_log = [
        {"judge_id": "judge_1", "verdict": v1, "note": n1},
        {"judge_id": "judge_2", "verdict": v2, "note": n2},
    ]

    def _route_capture_mismatch(mm_note: str) -> dict[str, Any]:
        mm_review_state = {
            "attempt_token": attempt_token,
            "state": "recapture_required",
            "tiebreaker_used": False,
        }
        updated_mm = record_behavior_verdict(
            behaviors_path,
            behavior_id=behavior_id,
            status="pending",
            verdict_note=mm_note,
            judges=judges_log,
            annotations=[],
            review_state=mm_review_state,
            clear_app_observation=True,
            _internal_verified_reconcile=True,
        )
        if map_path and os.path.isfile(map_path) and updated_mm.get("pair_id"):
            aggregate_pair_verdict_onto_map(map_path, behaviors_path, str(updated_mm["pair_id"]))
        return {
            "behavior_id": behavior_id,
            "agreed": v1 == v2,
            "action": "recapture_required",
            "final_status": "pending",
            "verdict_note": mm_note,
            "judges": judges_log,
        }

    if eff_tb_v is None:
        if prev_review.get("attempt_token") == attempt_token and prev_review.get("tiebreaker_used"):
            raise ValueError(
                f"Behavior '{behavior_id}' already consumed its single tiebreaker for this capture; "
                "record a fresh capture and re-run prepare before re-judging."
            )
        if v1 == "capture_mismatch" or v2 == "capture_mismatch":
            mm_note = n1 if v1 == "capture_mismatch" else n2
            return _route_capture_mismatch(mm_note)
        if v1 == v2:
            final_status = v1
            note = n1
            agreed = True
            action = "recorded"
            resolved_anns = anns_1 or anns_2
            new_review_state = {"attempt_token": attempt_token, "state": "final", "tiebreaker_used": False}
        else:
            judge_job_dir = str(
                job_meta.get("judge_job_dir") or os.path.join(resolved_jobs_root, "judges", job_meta["job_id"])
            )
            os.makedirs(judge_job_dir, exist_ok=True)
            tb_prompt_path = os.path.join(judge_job_dir, "judge_tiebreaker_prompt.md")
            tb_body = str(job_meta.get("tiebreaker_prompt_body") or "")
            if tb_body:
                with open(tb_prompt_path, "w", encoding="utf-8") as fh:
                    fh.write(tb_body)

            split_review_state = {
                "attempt_token": attempt_token,
                "state": "awaiting_tiebreaker",
                "tiebreaker_used": False,
                "initial_judges": judges_log,
                "tiebreaker_prompt": tb_prompt_path,
            }
            updated = record_behavior_verdict(
                behaviors_path,
                behavior_id=behavior_id,
                status="under_review",
                verdict_note="Initial judges split; awaiting single blind tiebreaker review.",
                judges=judges_log,
                review_state=split_review_state,
                _internal_verified_reconcile=True,
            )
            if map_path and os.path.isfile(map_path) and updated.get("pair_id"):
                aggregate_pair_verdict_onto_map(map_path, behaviors_path, str(updated["pair_id"]))
            return {
                "behavior_id": behavior_id,
                "agreed": False,
                "action": "rejudge_once",
                "final_status": "under_review",
                "tiebreaker_prompt": tb_prompt_path,
                "judges": judges_log,
            }
    else:
        if prev_review.get("attempt_token") != attempt_token or prev_review.get("state") != "awaiting_tiebreaker":
            raise ValueError(
                f"Behavior '{behavior_id}' is not awaiting a tiebreaker on the active prepared attempt "
                "(or tiebreaker was already consumed)."
            )
        if prev_review.get("tiebreaker_used"):
            raise ValueError(f"Second tiebreaker is forbidden for '{behavior_id}' on the same prepared attempt.")

        recorded_initial = prev_review.get("initial_judges") or []
        if len(recorded_initial) == 2:
            if recorded_initial[0].get("verdict") != v1 or recorded_initial[1].get("verdict") != v2:
                raise ValueError(
                    "Initial Judge #1 and Judge #2 verdicts cannot be altered during tiebreaker reconciliation."
                )

        vt = _norm_tiebreaker_verdict(eff_tb_v)
        nt = _validate_judge_note(eff_tb_n, "Tiebreaker Judge")
        judges_log.append({"judge_id": "judge_tiebreaker", "verdict": vt, "note": nt})
        if vt == "capture_mismatch":
            return _route_capture_mismatch(nt)

        agreed = False
        votes = [v1, v2, vt]
        if votes.count("implemented") >= 2:
            final_status = "implemented"
        elif votes.count("missing") >= 2:
            final_status = "missing"
        else:
            final_status = "unresolved"
        note = nt
        resolved_anns = anns_tb or (anns_1 if v1 == final_status else anns_2)
        action = "recorded_after_tiebreaker"
        new_review_state = {"attempt_token": attempt_token, "state": "final", "tiebreaker_used": True}

    updated = record_behavior_verdict(
        behaviors_path,
        behavior_id=behavior_id,
        status=final_status,
        verdict_note=note,
        judges=judges_log,
        annotations=resolved_anns,
        review_state=new_review_state,
        _internal_verified_reconcile=True,
    )

    pair_id = updated.get("pair_id")
    if map_path and os.path.isfile(map_path) and pair_id:
        aggregate_pair_verdict_onto_map(map_path, behaviors_path, str(pair_id))

    return {
        "behavior_id": behavior_id,
        "agreed": agreed,
        "action": action,
        "final_status": final_status,
        "verdict_note": note,
        "annotations": resolved_anns,
        "judges": judges_log,
    }
