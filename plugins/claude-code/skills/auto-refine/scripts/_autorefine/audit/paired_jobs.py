"""Paired blind-observer (`observer/<job_id>/`) and gated two-judge (`judges/<job_id>/`) job planner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from typing import Any

from _autorefine.audit.frame_staging import (
    collect_capture_dir_frames,
    collect_native_run_frames,
    label_for_interaction_frame,
)
from _autorefine.audit.prompts import (
    build_judge_prompt_text,
    build_observer_prompt_text,
    extract_verbatim_quotes,
    fence_untrusted_evidence,
    format_behavior_for_judge,
    format_guidelines_block,
    format_named_refs_block,
    resolve_default_read_tool,
)
from _autorefine.common import link_or_copy_file, load_json, save_json, sha256_file
from _autorefine.map import extract_capture_frames, load_map
from _autorefine.session.pacing import evaluate_state


def _should_schedule_regression_pass(session_abs: str) -> bool:
    """Return True when all behaviors are currently implemented but `state.json` still requires more rounds/time."""
    state_path = os.path.join(session_abs, "state.json")
    if not os.path.isfile(state_path):
        return False
    try:
        state = load_json(state_path)
        ev = evaluate_state(state, for_wave=True, session_dir=session_abs)
        return ev.get("action") == "continue"
    except Exception:
        return False


_NEUTRAL_OBSERVER_LABEL_RE = re.compile(
    r"^(?:before|after|settled|initial|end|final|t_?\d+ms|[+-]?\d+ms|frame_?\d+)$",
    re.IGNORECASE,
)


def _sanitize_observer_frame_label(label: str) -> str:
    safe_lbl = re.sub(r"[^a-zA-Z0-9_+-]+", "_", label or "").strip("_")
    if safe_lbl and _NEUTRAL_OBSERVER_LABEL_RE.match(safe_lbl):
        return safe_lbl
    return "frame"


def _stable_observer_job_id(edge_id: str, capture_digest: str) -> str:
    edge_digest = hashlib.sha256(edge_id.encode("utf-8")).hexdigest()[:12]
    return f"obs_{edge_digest}_{capture_digest[:8]}"


def _observation_matches_capture(
    beh: dict[str, Any],
    *,
    session_abs: str,
    current_app_hashes: set[str],
) -> bool:
    obs = beh.get("app_observation")
    if not isinstance(obs, dict) or not str(obs.get("then_app") or "").strip():
        return False
    recorded_frames = [str(f).strip() for f in (obs.get("frames") or []) if str(f).strip()]
    if not recorded_frames:
        return False
    stored_hashes = [str(h).strip() for h in (obs.get("frame_sha256s") or []) if str(h).strip()]
    if stored_hashes and not set(stored_hashes).issubset(current_app_hashes):
        return False
    for raw_frame in recorded_frames:
        resolved = raw_frame if os.path.isabs(raw_frame) else os.path.join(session_abs, raw_frame)
        if not os.path.isfile(resolved):
            return False
        if sha256_file(resolved) not in current_app_hashes:
            return False
    return True


def _resolve_frames_from_edge_capture(capture: Any, session_abs: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in extract_capture_frames(capture):
        cand = raw if os.path.isabs(raw) else os.path.join(session_abs, raw)
        if os.path.isfile(cand):
            out.append((label_for_interaction_frame(cand), cand))
    return out


def prepare_pair_jobs(
    *,
    session_dir: str,
    source_captures_dir: str,
    app_run_dir: str | None = None,
    app_captures_dir: str | None = None,
    out_dir: str | None = None,
    include_implemented: bool = False,
    read_tool_name: str | None = None,
) -> dict[str, Any]:
    """Build isolated blind app-observation jobs and gated two-judge paired comparison jobs grouped by `edge_id`."""
    if not app_run_dir and not app_captures_dir:
        raise ValueError("Either --app-run-dir or --app-captures is required.")

    effective_read_tool = resolve_default_read_tool(read_tool_name)
    session_abs = os.path.abspath(session_dir)
    brief_path = os.path.join(session_abs, "brief.json")
    behaviors_path = os.path.join(session_abs, "behaviors.json")
    map_path = os.path.join(session_abs, "exploration_map.json")
    brief = load_json(brief_path) if os.path.isfile(brief_path) else {}
    b_data = load_json(behaviors_path) if os.path.isfile(behaviors_path) else {"behaviors": []}
    edges_by_id: dict[str, dict[str, Any]] = {}
    if os.path.isfile(map_path):
        raw_map = load_map(map_path)
        for edge in raw_map.get("edges") or []:
            if isinstance(edge, dict) and edge.get("id"):
                edges_by_id[str(edge["id"])] = edge

    source = brief.get("source") or {}
    destination = brief.get("destination") or {}
    is_paired = not bool(source.get("self_reference", False))
    quotes = extract_verbatim_quotes(brief, require_non_empty=is_paired)
    instructions_txt = json.dumps(quotes, indent=2)

    all_behaviors = [b for b in (b_data.get("behaviors") or []) if isinstance(b, dict)]
    if not all_behaviors:
        raise ValueError(f"No behaviors recorded in {behaviors_path}; record source behaviors first.")

    active_behaviors = [
        b for b in all_behaviors if include_implemented or str(b.get("status") or "pending") != "implemented"
    ]
    regression_pass = False
    if not active_behaviors and _should_schedule_regression_pass(session_abs):
        active_behaviors = list(all_behaviors)
        regression_pass = True

    jobs_root = os.path.abspath(out_dir or os.path.join(session_abs, "pair_jobs"))
    observer_root = os.path.join(jobs_root, "observer")
    judges_root = os.path.join(jobs_root, "judges")
    os.makedirs(observer_root, exist_ok=True)
    os.makedirs(judges_root, exist_ok=True)

    source_kind = str(source.get("kind") or "prototype")
    source_label = "prototype" if source_kind == "prototype" else "source product"
    app_label = str(destination.get("name") or destination.get("target") or "app")
    guidelines_txt = format_guidelines_block(brief)
    named_refs_txt = format_named_refs_block(brief)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for beh in active_behaviors:
        eid = str(beh.get("edge_id") or "default")
        grouped.setdefault(eid, []).append(beh)

    jobs: list[dict[str, Any]] = []
    internal_jobs: dict[str, dict[str, Any]] = {}

    for idx, (eid, beh_list) in enumerate(sorted(grouped.items()), start=1):
        job_id = f"pair_{idx:03d}_{eid}"
        edge_obj = edges_by_id.get(eid) or {}

        src_raw = _resolve_frames_from_edge_capture(edge_obj.get("source_capture"), session_abs)
        if not src_raw:
            src_raw = collect_capture_dir_frames(source_captures_dir, eid)
        if not src_raw:
            raise ValueError(f"Zero source frames found for edge '{eid}' under '{source_captures_dir}'.")

        capture_notes: list[str] = []
        if app_captures_dir:
            app_raw = collect_capture_dir_frames(app_captures_dir, eid)
        else:
            assert app_run_dir is not None
            app_raw, capture_notes = collect_native_run_frames(app_run_dir, eid)
        if not app_raw:
            raise ValueError(f"Zero verified app frames found for edge '{eid}'.")

        app_frame_hashes: list[str] = []
        capture_hasher = hashlib.sha256()
        attempt_hasher = hashlib.sha256()
        for f_i, (_lbl, src_p) in enumerate(src_raw):
            attempt_hasher.update(f"src:{f_i}:{sha256_file(src_p)}\n".encode("utf-8"))
        for f_i, (_lbl, app_p) in enumerate(app_raw):
            f_sha = sha256_file(app_p)
            app_frame_hashes.append(f_sha)
            capture_hasher.update(f"{f_i}:{f_sha}\n".encode("utf-8"))
            attempt_hasher.update(f"app:{f_i}:{f_sha}\n".encode("utf-8"))
        capture_digest = capture_hasher.hexdigest()
        current_app_hash_set = set(app_frame_hashes)

        obs_job_id = _stable_observer_job_id(eid, capture_digest)
        obs_job_dir = os.path.join(observer_root, obs_job_id)
        obs_frames_dir = os.path.join(obs_job_dir, "frames")
        os.makedirs(obs_frames_dir, exist_ok=True)

        obs_staged_app: list[str] = []
        for f_i, (lbl, app_p) in enumerate(app_raw):
            obs_lbl = _sanitize_observer_frame_label(lbl)
            dst_obs = os.path.join(obs_frames_dir, f"app_{f_i:02d}_{obs_lbl}.png")
            os.makedirs(os.path.dirname(dst_obs), exist_ok=True)
            if not os.path.isfile(dst_obs):
                shutil.copy2(app_p, dst_obs)
            obs_staged_app.append(dst_obs)

        obs_token_map: dict[str, str] = {}
        trigger_lines: list[str] = []
        for t_i, b in enumerate(beh_list, start=1):
            tok = f"obs_{t_i:02d}"
            obs_token_map[tok] = str(b["behavior_id"])
            trigger_lines.append(
                f"- `{tok}`: Given {fence_untrusted_evidence(str(b['given']))} — "
                f"When {fence_untrusted_evidence(str(b['when']))}"
            )
            attempt_hasher.update(f"beh:{b['behavior_id']}:{b.get('then_source', '')}\n".encode("utf-8"))
        attempt_token = attempt_hasher.hexdigest()

        obs_prompt = build_observer_prompt_text(
            read_tool_name=effective_read_tool,
            staged_app_frames=obs_staged_app,
            trigger_lines=trigger_lines,
        )
        obs_prompt_path = os.path.join(obs_job_dir, "observe_app_prompt.md")
        with open(obs_prompt_path, "w", encoding="utf-8") as fh:
            fh.write(obs_prompt)

        all_observed = all(
            _observation_matches_capture(b, session_abs=session_abs, current_app_hashes=current_app_hash_set)
            for b in beh_list
        )

        judge_job_dir = os.path.join(judges_root, job_id)
        if os.path.exists(judge_job_dir):
            shutil.rmtree(judge_job_dir)

        judge_1_path: str | None = None
        judge_2_path: str | None = None
        staged_source: list[str] = []
        staged_app: list[str] = list(obs_staged_app)
        phase = "awaiting_app_observation"
        tb_text = ""

        if all_observed:
            phase = "ready_for_judges"
            judge_frames_dir = os.path.join(judge_job_dir, "frames")
            os.makedirs(judge_frames_dir, exist_ok=True)
            for f_i, (lbl, src_p) in enumerate(src_raw):
                safe_lbl = re.sub(r"[^a-zA-Z0-9_+-]+", "_", lbl)
                dst_p = os.path.join(judge_frames_dir, f"source_{f_i:02d}_{safe_lbl}.png")
                link_or_copy_file(src_p, dst_p)
                staged_source.append(dst_p)
            staged_app = []
            for f_i, (lbl, app_p) in enumerate(app_raw):
                obs_lbl = _sanitize_observer_frame_label(lbl)
                dst_p = os.path.join(judge_frames_dir, f"app_{f_i:02d}_{obs_lbl}.png")
                link_or_copy_file(app_p, dst_p)
                staged_app.append(dst_p)

            beh_lines = [format_behavior_for_judge(b, source_label=source_label, app_label=app_label) for b in beh_list]
            all_frames_ordered = staged_source + staged_app
            notes_txt = (
                "\n".join(f"- {n}" for n in capture_notes)
                if capture_notes
                else "- Frames are ordered chronologically around the input."
            )
            std_schema = (
                "Cite exact `source_NN` / `app_NN` frame filenames in every `note`. "
                'Return structured JSON with `verdicts`: `[{"behavior_id": "...", '
                '"verdict": "implemented" | "missing" | "capture_mismatch", '
                '"note": "concrete frame evidence", "annotations": [{"x": 0.0, "y": 0.0, "w": 0.2, "h": 0.2, '
                '"label": "...", "side": "both"}]}]`.'
            )

            for judge_num in (1, 2):
                jp_text = build_judge_prompt_text(
                    role_header=f"You are independent blind Judge #{judge_num}",
                    verdict_schema=std_schema,
                    source_label=source_label,
                    source_kind=source_kind,
                    app_label=app_label,
                    read_tool_name=effective_read_tool,
                    all_frames_ordered=all_frames_ordered,
                    instructions_txt=instructions_txt,
                    guidelines_txt=guidelines_txt,
                    named_refs_txt=named_refs_txt,
                    notes_txt=notes_txt,
                    beh_lines=beh_lines,
                )
                jp_path = os.path.join(judge_job_dir, f"judge_{judge_num}_prompt.md")
                with open(jp_path, "w", encoding="utf-8") as fh:
                    fh.write(jp_text)
                if judge_num == 1:
                    judge_1_path = jp_path
                else:
                    judge_2_path = jp_path

            tb_text = build_judge_prompt_text(
                role_header="You are the independent blind Tiebreaker Judge",
                verdict_schema=(
                    "Cite exact `source_NN` / `app_NN` frame filenames in every `note`. "
                    'Return structured JSON with `verdicts`: `[{"behavior_id": "...", '
                    '"verdict": "implemented" | "missing" | "inconclusive" | "capture_mismatch", '
                    '"note": "concrete frame evidence", "annotations": []}]`.'
                ),
                source_label=source_label,
                source_kind=source_kind,
                app_label=app_label,
                read_tool_name=effective_read_tool,
                all_frames_ordered=all_frames_ordered,
                instructions_txt=instructions_txt,
                guidelines_txt=guidelines_txt,
                named_refs_txt=named_refs_txt,
                notes_txt=notes_txt,
                beh_lines=beh_lines,
            )

        jobs.append(
            {
                "job_id": job_id,
                "edge_id": eid,
                "phase": phase,
                "read_tool": effective_read_tool,
                "regression_pass": regression_pass,
                "behavior_ids": [str(b["behavior_id"]) for b in beh_list],
                "observer_trigger_map": obs_token_map,
                "source_frame_count": len(src_raw),
                "app_frame_count": len(app_raw),
                "source_frames": staged_source,
                "app_frames": staged_app,
                "observe_app_prompt": obs_prompt_path,
                "judge_1_prompt": judge_1_path,
                "judge_2_prompt": judge_2_path,
            }
        )

        for b in beh_list:
            internal_jobs[str(b["behavior_id"])] = {
                "job_id": job_id,
                "edge_id": eid,
                "phase": phase,
                "attempt_token": attempt_token,
                "judge_job_dir": judge_job_dir,
                "tiebreaker_prompt_body": tb_text,
            }

    save_json(
        os.path.join(jobs_root, "internal_plan.json"),
        {
            "session_dir": session_abs,
            "jobs_root": jobs_root,
            "regression_pass": regression_pass,
            "behaviors": internal_jobs,
        },
    )

    plan = {
        "session_dir": session_abs,
        "jobs_root": jobs_root,
        "regression_pass": regression_pass,
        "job_count": len(jobs),
        "jobs": jobs,
    }
    plan_path = os.path.join(jobs_root, "pair_audit_plan.json")
    save_json(plan_path, plan)
    return {"plan_path": plan_path, **plan}
