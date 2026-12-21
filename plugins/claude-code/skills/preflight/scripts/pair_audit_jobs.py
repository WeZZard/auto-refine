#!/usr/bin/env python3
"""
Prepare isolated blind app-behavior observation jobs, two-judge paired comparison
jobs, and reconcile independent judge verdicts for auto-refine sessions.

Guarantees:
  - Native `ui-capture` hyphenated case slugs (`panel_open` -> `cases/panel-open/`)
    and multi-input scenarios (`<scenario>/<input_id>/motion.json`) resolve
    deterministically and fail closed on zero frames or failed manifest cases.
  - Physical and semantic blind isolation: `pair_jobs/observer/<job_id>/` contains
    ONLY `app_*` frames and opaque trigger IDs (`obs_01`) with zero `behavior_id`,
    `source_*` frames, or judge prompts; `pair_jobs/judges/<job_id>/` is emitted
    only after blind `app_observation` is recorded.
  - Fail-closed verdict reconciliation: requires a prepared job, blind `app_observation`,
    and frame-citing notes from two independent judges; persists `under_review`
    immediately on initial split (`exit 11`), emits a single blind tiebreaker prompt
    (`implemented | missing | inconclusive`), and maps `inconclusive` to `unresolved`.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import importlib
import json
import os
import re
import shutil
import sys
from typing import Any

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

FRAME_CITATION_RE = re.compile(r"(?:app_\d+|source_\d+|frame_\d+|before\.png|settled\.png|\.[pP][nN][gG]\b)")


def _load_sibling(name: str) -> Any:
    return importlib.import_module(name)


def load_json(path: str) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def save_json(path: str, payload: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _link_or_copy(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst):
        os.unlink(dst)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _slug_variants(raw: str | None) -> list[str]:
    if not raw:
        return []
    val = str(raw).strip()
    hyph = re.sub(r"[^a-z0-9]+", "-", val.lower()).strip("-")
    under = hyph.replace("-", "_")
    out: list[str] = []
    for item in (val, hyph, under):
        if item and item not in out:
            out.append(item)
    return out


def _parse_ms_from_filename(filename: str) -> int | None:
    base = os.path.basename(filename)
    m = re.search(r"t_(\d+)ms\.png$", base)
    if m:
        return int(m.group(1))
    m2 = re.search(r"([+-]?\d+)ms\.png$", base)
    if m2:
        return int(m2.group(1))
    return None


def _label_for_interaction_frame(filename: str) -> str:
    base = os.path.basename(filename)
    if base == "before.png":
        return "before"
    if base == "settled.png":
        return "settled"
    ms = _parse_ms_from_filename(base)
    if ms is not None:
        return f"+{ms}ms"
    return os.path.splitext(base)[0]


def _read_folder_frames(folder: str) -> list[tuple[str, str]]:
    """
    Read ordered frames from an interaction capture folder, honoring `motion.json["frames"]`
    first so stale PNGs are never picked up.
    """
    if not os.path.isdir(folder):
        return []
    motion_path = os.path.join(folder, "motion.json")
    if os.path.isfile(motion_path):
        motion = load_json(motion_path)
        frame_names = motion.get("frames")
        if isinstance(frame_names, list) and frame_names:
            out: list[tuple[str, str]] = []
            for fn in frame_names:
                fp = os.path.join(folder, os.path.basename(str(fn)))
                if os.path.isfile(fp):
                    out.append((_label_for_interaction_frame(fp), fp))
            if out:
                return out

    before_p = os.path.join(folder, "before.png")
    step_ps = sorted(
        glob.glob(os.path.join(folder, "t_*ms.png")),
        key=lambda p: (_parse_ms_from_filename(p) or 0, p),
    )
    settled_p = os.path.join(folder, "settled.png")
    out = []
    if os.path.isfile(before_p):
        out.append(("before", before_p))
    for sp in step_ps:
        out.append((_label_for_interaction_frame(sp), sp))
    if os.path.isfile(settled_p):
        out.append(("settled", settled_p))
    return out


def _is_native_run_dir(root: str) -> bool:
    abs_r = os.path.abspath(root)
    return os.path.isfile(os.path.join(abs_r, "run_manifest.json")) or (
        os.path.isdir(os.path.join(abs_r, "cases")) and os.path.isdir(os.path.join(abs_r, "slices"))
    )


def _collect_capture_dir_frames(
    capture_root: str,
    scenario_id: str,
    input_id: str | None = None,
) -> list[tuple[str, str]]:
    """
    Locate frames in a capture directory (`<root>/<scenario>/<input>/` or `<root>/<scenario>.png`),
    matching exact `input_id` when multi-input subdirectories exist and honoring `motion.json`.
    """
    root = os.path.abspath(capture_root)
    if _is_native_run_dir(root):
        frames, _ = _collect_native_run_frames(root, scenario_id, pair_id=input_id)
        return frames

    sc_variants = _slug_variants(scenario_id)
    in_variants = _slug_variants(input_id)

    if in_variants:
        for sc in sc_variants:
            for inp in in_variants:
                frames = _read_folder_frames(os.path.join(root, sc, inp))
                if frames:
                    return frames
        for inp in in_variants:
            frames = _read_folder_frames(os.path.join(root, inp))
            if frames:
                return frames

    for sc in sc_variants:
        sc_dir = os.path.join(root, sc)
        if os.path.isdir(sc_dir):
            direct = _read_folder_frames(sc_dir)
            if direct:
                return direct
            subdirs = [
                os.path.join(sc_dir, d)
                for d in sorted(os.listdir(sc_dir))
                if os.path.isdir(os.path.join(sc_dir, d))
            ]
            if in_variants:
                # Specific input requested under multi-input scenario, but did not match above.
                continue
            if len(subdirs) == 1:
                single = _read_folder_frames(subdirs[0])
                if single:
                    return single
            elif len(subdirs) > 1:
                raise ValueError(
                    f"Scenario '{scenario_id}' has multiple captured inputs {[os.path.basename(d) for d in subdirs]}; "
                    "specify --pair-id matching the target input_id on upsert-behavior."
                )

    for cand in (*in_variants, *sc_variants):
        static_png = os.path.join(root, f"{cand}.png")
        if os.path.isfile(static_png):
            return [("settled", static_png)]
    return []


def _is_failed_manifest_case(entry: dict[str, Any]) -> bool:
    if str(entry.get("status") or "").strip().lower() == "failed":
        return True
    if entry.get("failure_reason"):
        return True
    if entry.get("integrity_verified") is False:
        return True
    exit_code = entry.get("exit_code")
    if exit_code is not None and int(exit_code) != 0:
        return True
    return False


def _resolve_native_case_id(run_abs: str, scenario_id: str, pair_id: str | None = None) -> str | None:
    """
    Resolve a scenario/pair identifier to a verified native `case_id` under `run_abs`,
    honoring hyphenated recorder slugs and rejecting failed manifest cases.
    """
    candidates = _slug_variants(pair_id) + _slug_variants(scenario_id)
    cand_set = set(candidates)

    manifest_path = os.path.join(run_abs, "run_manifest.json")
    if os.path.isfile(manifest_path):
        manifest = load_json(manifest_path)
        for item in manifest.get("cases") or []:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("case_id") or "")
            raw_cid = str(item.get("raw_case_id") or "")
            item_keys = set(_slug_variants(cid) + _slug_variants(raw_cid))
            if item_keys & cand_set:
                if _is_failed_manifest_case(item):
                    raise ValueError(
                        f"Refusing to audit failed capture case '{cid}' "
                        f"(reason: {item.get('failure_reason') or item.get('status') or item.get('exit_code')})."
                    )
                return cid

    for cand in candidates:
        if os.path.isdir(os.path.join(run_abs, "slices", cand)) or os.path.isdir(os.path.join(run_abs, "cases", cand)):
            return cand
    return None


def _collect_native_run_frames(
    run_dir: str,
    scenario_id: str,
    pair_id: str | None = None,
    pre_input_ms: int = 80,
    max_window_ms: int | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """
    Collect timed sliced frames from a native `ui-capture` run directory (`run-<N>/`)
    anchored on the first `phase == "test"` input timestamp in `input_events.jsonl`.
    Never falls back to `cases/<case_id>/*.png` (`settle_check.png`).
    """
    run_abs = os.path.abspath(run_dir)
    resolved_cid = _resolve_native_case_id(run_abs, scenario_id, pair_id=pair_id)
    notes: list[str] = []
    if not resolved_cid:
        return ([], notes)

    case_dir = os.path.join(run_abs, "cases", resolved_cid)
    meta_path = os.path.join(case_dir, "recording_meta.json")
    rec_start = 0.0
    target_fps = 60.0
    if os.path.isfile(meta_path):
        meta = load_json(meta_path)
        rec_start = float(meta.get("record_start_media_time") or 0.0)
        target_fps = float(meta.get("target_fps") or 60.0)
        if meta.get("recorder") == "native-sck":
            notes.append("The macOS screen recorder emits frames when screen contents change, up to 60 fps.")

    events_path = os.path.join(case_dir, "input_events.jsonl")
    input_video_sec: float | None = None
    if os.path.isfile(events_path):
        with open(events_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if str(ev.get("phase") or "test") != "test":
                    continue
                if "t" in ev and rec_start > 0.0:
                    input_video_sec = max(0.0, float(ev["t"]) - rec_start)
                    break

    slices_case = os.path.join(run_abs, "slices", resolved_cid)
    frame_candidates: dict[int, str] = {}
    if os.path.isdir(slices_case):
        for png in sorted(glob.glob(os.path.join(slices_case, "*", "frame_*.png"))):
            m = re.search(r"frame_(\d+)\.png$", png)
            if m:
                frame_candidates.setdefault(int(m.group(1)), png)

    if not frame_candidates:
        return ([], notes)

    ordered_indices = sorted(frame_candidates)
    out: list[tuple[str, str]] = []
    for idx in ordered_indices:
        pts_sec = idx / target_fps
        if input_video_sec is not None:
            offset_ms = round((pts_sec - input_video_sec) * 1000.0)
            if offset_ms < -abs(pre_input_ms) and idx != ordered_indices[0]:
                continue
            if max_window_ms is not None and offset_ms > max_window_ms and idx != ordered_indices[-1]:
                continue
            label = f"{offset_ms:+d}ms"
        else:
            label = f"{round(pts_sec * 1000.0)}ms"
        out.append((label, frame_candidates[idx]))

    return (out, notes)


def _extract_verbatim_quotes(brief: dict[str, Any], *, require_non_empty: bool) -> list[str]:
    quotes = [
        str(item.get("quote"))
        for item in (brief.get("instructions") or [])
        if isinstance(item, dict) and str(item.get("quote") or "").strip()
    ]
    if require_non_empty and not quotes:
        raise ValueError(
            "Paired session brief.json contains zero verbatim user instructions; "
            "record the user's request via session_brief.py init --instruction before preparing judge prompts."
        )
    return quotes


def _format_guidelines_block(brief: dict[str, Any]) -> str:
    guidelines = [g for g in (brief.get("guidelines") or []) if isinstance(g, dict)]
    if not guidelines:
        target = brief.get("product_b_target") or {}
        plat = " ".join(
            x
            for x in [
                str(target.get("platform") or ""),
                str(target.get("version") or ""),
                str(target.get("ui_technology") or ""),
            ]
            if x
        ).strip()
        return f"- Target platform: {plat or 'unspecified'} (no cached vendor pages attached)"
    lines = []
    for g in guidelines:
        lines.append(
            f"- {g.get('title')} ({g.get('platform')} {g.get('version')}, retrieved {g.get('retrieved_at')}): "
            f"{g.get('saved_path')} [source: {g.get('url')}]"
        )
    return "\n".join(lines)


def _format_named_refs_block(brief: dict[str, Any]) -> str:
    refs = [r for r in (brief.get("named_references") or []) if isinstance(r, dict)]
    if not refs:
        return "None."
    lines = []
    for r in refs:
        imgs = [
            f"{im.get('path')} (source: {im.get('source_url') or 'reference'})"
            for im in (r.get("images") or [])
            if isinstance(im, dict) and im.get("path")
        ]
        suffix = f" — example images: {', '.join(imgs)}" if imgs else ""
        lines.append(f"- {r.get('name')}: {r.get('notes') or 'named reference'}{suffix}")
    return "\n".join(lines)


def _should_schedule_regression_pass(session_abs: str) -> bool:
    """Return True when all behaviors are currently implemented but state.json still requires more rounds/time."""
    state_path = os.path.join(session_abs, "state.json")
    if not os.path.isfile(state_path):
        return False
    try:
        rc = _load_sibling("refine_controller")
        state = rc.load_json(state_path)
        ev = rc.evaluate_state(state, for_wave=True, session_dir=session_abs)
        return ev.get("action") == "continue"
    except Exception:
        return False


def _build_judge_prompt_text(
    *,
    role_header: str,
    verdict_schema: str,
    source_label: str,
    source_kind: str,
    app_label: str,
    read_tool_name: str,
    all_frames_ordered: list[str],
    instructions_txt: str,
    guidelines_txt: str,
    named_refs_txt: str,
    notes_txt: str,
    beh_lines: list[str],
) -> str:
    return (
        f"{role_header} comparing a source artifact ({source_label}, kind: `{source_kind}`) "
        f"and the target application ({app_label}).\n\n"
        f"CRITICAL RULE: Read strictly ONE `.png` frame per turn using {read_tool_name}, in this exact order "
        "(all `source_*` frames first, then all `app_*` frames):\n"
        + "\n".join(f"  {p}" for p in all_frames_ordered)
        + "\n\nUser instructions (verbatim — never paraphrase or ignore):\n"
        + instructions_txt
        + "\n\nOfficial platform design guidelines:\n"
        + guidelines_txt
        + "\n\nNamed references:\n"
        + named_refs_txt
        + "\n\nCapture notes:\n"
        + notes_txt
        + "\n\nBehaviors identified from the source to judge:\n"
        + "\n".join(beh_lines)
        + "\n\nTask:\n"
        f"For each `behavior_id` above, decide whether {app_label} implements the behavior shown in {source_label}, "
        "read through the verbatim user instructions and platform guidelines (not pixel copying; for example, a wireframe's "
        "visual skin is placeholder while purposeful transitions carry over, and standard platform sheet/control behaviors "
        "satisfy wireframe shortcuts when requested by the instructions).\n"
        f"{verdict_schema}\n"
    )


def prepare_pair_jobs(
    *,
    session_dir: str,
    source_captures_dir: str,
    app_run_dir: str | None = None,
    app_captures_dir: str | None = None,
    out_dir: str | None = None,
    include_implemented: bool = False,
    read_tool_name: str = "read_file",
) -> dict[str, Any]:
    """
    Build isolated blind app-observation jobs (`observer/<job_id>/`) and gated
    two-judge paired comparison jobs (`judges/<job_id>/`, emitted only once blind
    `app_observation` is recorded).
    """
    if not app_run_dir and not app_captures_dir:
        raise ValueError("Either --app-run-dir or --app-captures is required.")

    session_abs = os.path.abspath(session_dir)
    brief_path = os.path.join(session_abs, "brief.json")
    behaviors_path = os.path.join(session_abs, "behaviors.json")
    brief = load_json(brief_path) if os.path.isfile(brief_path) else {}
    b_data = load_json(behaviors_path) if os.path.isfile(behaviors_path) else {"behaviors": []}

    prod_a = brief.get("product_a") or {}
    is_paired = not bool(prod_a.get("self_reference", False))
    quotes = _extract_verbatim_quotes(brief, require_non_empty=is_paired)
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

    source_label = str(b_data.get("source_label") or prod_a.get("label") or "wireframe")
    source_kind = str(prod_a.get("kind") or "html_wireframe")
    app_label = str(b_data.get("app_label") or (brief.get("product_b_target") or {}).get("label") or "app")
    guidelines_txt = _format_guidelines_block(brief)
    named_refs_txt = _format_named_refs_block(brief)

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for beh in active_behaviors:
        sid = str(beh.get("scenario_id") or "default")
        pid = str(beh.get("pair_id") or "")
        grouped.setdefault((sid, pid), []).append(beh)

    jobs: list[dict[str, Any]] = []
    internal_jobs: dict[str, dict[str, Any]] = {}

    for idx, ((sid, pid), beh_list) in enumerate(sorted(grouped.items()), start=1):
        suffix = f"__{pid}" if pid and pid != sid else ""
        job_id = f"pair_{idx:03d}_{sid}{suffix}"

        src_raw = _collect_capture_dir_frames(source_captures_dir, sid, input_id=pid or None)
        if not src_raw:
            raise ValueError(
                f"Zero source frames found for scenario '{sid}'"
                + (f" (pair '{pid}')" if pid else "")
                + f" under '{source_captures_dir}'."
            )

        capture_notes: list[str] = []
        if app_captures_dir:
            app_raw = _collect_capture_dir_frames(app_captures_dir, sid, input_id=pid or None)
        else:
            assert app_run_dir is not None
            app_raw, capture_notes = _collect_native_run_frames(app_run_dir, sid, pair_id=pid or None)
        if not app_raw:
            raise ValueError(
                f"Zero verified app frames found for scenario '{sid}'"
                + (f" (pair '{pid}')" if pid else "")
                + "."
            )

        # 1. Stage strictly isolated blind observer workspace (`observer/<job_id>/`: app_* frames ONLY).
        obs_job_dir = os.path.join(observer_root, job_id)
        if os.path.exists(obs_job_dir):
            shutil.rmtree(obs_job_dir)
        obs_frames_dir = os.path.join(obs_job_dir, "frames")
        os.makedirs(obs_frames_dir, exist_ok=True)

        obs_staged_app: list[str] = []
        attempt_hasher = hashlib.sha256()
        for f_i, (lbl, src_p) in enumerate(src_raw):
            attempt_hasher.update(f"src:{f_i}:{_sha256_file(src_p)}\n".encode("utf-8"))
        for f_i, (lbl, app_p) in enumerate(app_raw):
            safe_lbl = re.sub(r"[^a-zA-Z0-9_+-]+", "_", lbl)
            dst_obs = os.path.join(obs_frames_dir, f"app_{f_i:02d}_{safe_lbl}.png")
            _link_or_copy(app_p, dst_obs)
            obs_staged_app.append(dst_obs)
            attempt_hasher.update(f"app:{f_i}:{_sha256_file(app_p)}\n".encode("utf-8"))

        obs_token_map: dict[str, str] = {}
        trigger_lines: list[str] = []
        for t_i, b in enumerate(beh_list, start=1):
            tok = f"obs_{t_i:02d}"
            obs_token_map[tok] = str(b["behavior_id"])
            trigger_lines.append(f"- `{tok}`: Given {b['given']} — When {b['when']}")
            attempt_hasher.update(
                f"beh:{b['behavior_id']}:{b.get('then_source', '')}\n".encode("utf-8")
            )
        attempt_token = attempt_hasher.hexdigest()

        obs_prompt = (
            "You are a blind behavior observer for the target application.\n"
            f"Read strictly ONE `.png` frame per turn using {read_tool_name}, in this exact order:\n"
            + "\n".join(f"  {p}" for p in obs_staged_app)
            + "\n\nDo NOT inspect source code or any prototype/wireframe files.\n"
            "For each scenario trigger below, write down strictly what you observe on screen "
            "(what appears or disappears, where it is placed, how it moves over time across frames, "
            "its visible copy, and state changes), citing exact `app_NN_...png` frame filenames:\n"
            + "\n".join(trigger_lines)
            + "\n"
        )
        obs_prompt_path = os.path.join(obs_job_dir, "observe_app_prompt.md")
        with open(obs_prompt_path, "w", encoding="utf-8") as fh:
            fh.write(obs_prompt)

        # 2. Gate judge staging (`judges/<job_id>/`) on recorded blind app observations!
        all_observed = all(
            isinstance(b.get("app_observation"), dict)
            and bool(str((b.get("app_observation") or {}).get("then_app") or "").strip())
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

        if all_observed:
            phase = "ready_for_judges"
            judge_frames_dir = os.path.join(judge_job_dir, "frames")
            os.makedirs(judge_frames_dir, exist_ok=True)
            for f_i, (lbl, src_p) in enumerate(src_raw):
                safe_lbl = re.sub(r"[^a-zA-Z0-9_+-]+", "_", lbl)
                dst_p = os.path.join(judge_frames_dir, f"source_{f_i:02d}_{safe_lbl}.png")
                _link_or_copy(src_p, dst_p)
                staged_source.append(dst_p)
            staged_app = []
            for f_i, (lbl, app_p) in enumerate(app_raw):
                safe_lbl = re.sub(r"[^a-zA-Z0-9_+-]+", "_", lbl)
                dst_p = os.path.join(judge_frames_dir, f"app_{f_i:02d}_{safe_lbl}.png")
                _link_or_copy(app_p, dst_p)
                staged_app.append(dst_p)

            beh_lines: list[str] = []
            for b in beh_list:
                app_obs = str((b.get("app_observation") or {}).get("then_app") or "")
                motion_note = (b.get("source_evidence") or {}).get("motion_summary")
                mot_clause = f"\n  Observed source motion timing: {motion_note}" if motion_note else ""
                beh_lines.append(
                    f"- `{b['behavior_id']}` ({b.get('title')}):\n"
                    f"  Given: {b['given']}\n"
                    f"  When: {b['when']}\n"
                    f"  Observed on {source_label}: {b['then_source']}{mot_clause}\n"
                    f"  Blindly observed on {app_label}: {app_obs}"
                )

            all_frames_ordered = staged_source + staged_app
            notes_txt = (
                "\n".join(f"- {n}" for n in capture_notes)
                if capture_notes
                else "- Frames are ordered chronologically around the input."
            )
            std_schema = (
                "Cite exact `source_NN` / `app_NN` frame filenames in every `note`. "
                'Return structured JSON with `verdicts`: `[{"behavior_id": "...", "verdict": "implemented" | "missing", '
                '"note": "concrete frame evidence", "annotations": [{"x": 0.0, "y": 0.0, "w": 0.2, "h": 0.2, '
                '"label": "...", "side": "both"}]}]`.'
            )

            for judge_num in (1, 2):
                jp_text = _build_judge_prompt_text(
                    role_header=f"You are independent blind Judge #{judge_num}",
                    verdict_schema=std_schema,
                    source_label=source_label,
                    source_kind=source_kind,
                    app_label=app_label,
                    read_tool_name=read_tool_name,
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

            # Also pre-save prompt template inputs for an on-demand blind tiebreaker if Judge 1 & Judge 2 split.
            tb_text = _build_judge_prompt_text(
                role_header="You are the independent blind Tiebreaker Judge",
                verdict_schema=(
                    "Cite exact `source_NN` / `app_NN` frame filenames in every `note`. "
                    'Return structured JSON with `verdicts`: `[{"behavior_id": "...", '
                    '"verdict": "implemented" | "missing" | "inconclusive", '
                    '"note": "concrete frame evidence", "annotations": []}]`.'
                ),
                source_label=source_label,
                source_kind=source_kind,
                app_label=app_label,
                read_tool_name=read_tool_name,
                all_frames_ordered=all_frames_ordered,
                instructions_txt=instructions_txt,
                guidelines_txt=guidelines_txt,
                named_refs_txt=named_refs_txt,
                notes_txt=notes_txt,
                beh_lines=beh_lines,
            )
        else:
            tb_text = ""

        job_record = {
            "job_id": job_id,
            "scenario_id": sid,
            "pair_id": pid or None,
            "phase": phase,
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
        jobs.append(job_record)

        for b in beh_list:
            internal_jobs[str(b["behavior_id"])] = {
                "job_id": job_id,
                "phase": phase,
                "attempt_token": attempt_token,
                "judge_job_dir": judge_job_dir,
                "tiebreaker_prompt_body": tb_text,
            }

    internal_plan_path = os.path.join(jobs_root, "internal_plan.json")
    save_json(
        internal_plan_path,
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


def _validate_judge_note(note: str, judge_label: str) -> str:
    cleaned = (note or "").strip()
    if not cleaned:
        raise ValueError(f"{judge_label} requires a non-empty evidence note citing inspected frames.")
    if not FRAME_CITATION_RE.search(cleaned):
        raise ValueError(
            f"{judge_label} note must cite concrete frame filenames or frame tokens (e.g. 'app_00', 'source_00', '*.png')."
        )
    return cleaned


def reconcile_two_judges(
    *,
    behaviors_path: str,
    behavior_id: str,
    judge1_verdict: str,
    judge2_verdict: str,
    judge1_note: str = "",
    judge2_note: str = "",
    tiebreaker_verdict: str | None = None,
    tiebreaker_note: str = "",
    map_path: str | None = None,
    jobs_root: str | None = None,
) -> dict[str, Any]:
    """
    Fail-closed reconciliation of two independent blind judge verdicts for `behavior_id`:
      - Requires a prepared job in `internal_plan.json` in `ready_for_judges` phase,
        a recorded blind `app_observation`, and frame-citing notes from each judge.
      - Unanimous `implemented` or `missing`: commits final status immediately.
      - Initial split without tiebreaker: immediately transitions `behaviors.json`
        status to `under_review` (invalidating any prior `implemented` status),
        writes `judge_tiebreaker_prompt.md`, and exits `11` (`rejudge_once`).
      - Tiebreaker submission (allowed at most ONCE per prepared attempt):
        majority `implemented`/`missing` wins, while `inconclusive`/`unresolved`
        transitions to `unresolved`.
    """
    def _norm_primary(v: str) -> str:
        low = (v or "").strip().lower()
        mapping = {"matches": "implemented", "pass": "implemented", "differs": "missing", "fail": "missing"}
        normed = mapping.get(low, low)
        if normed not in ("implemented", "missing"):
            raise ValueError(f"Primary judge verdict '{v}' must be 'implemented' or 'missing'.")
        return normed

    def _norm_tiebreaker(v: str) -> str:
        low = (v or "").strip().lower()
        mapping = {
            "matches": "implemented",
            "pass": "implemented",
            "differs": "missing",
            "fail": "missing",
            "inconclusive": "unresolved",
        }
        normed = mapping.get(low, low)
        if normed not in ("implemented", "missing", "unresolved"):
            raise ValueError(
                f"Tiebreaker verdict '{v}' must be 'implemented', 'missing', or 'inconclusive'."
            )
        return normed

    if not os.path.isfile(behaviors_path):
        raise FileNotFoundError(f"behaviors.json not found at {behaviors_path}")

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
    target_beh: dict[str, Any] | None = None
    for item in b_data.get("behaviors") or []:
        if isinstance(item, dict) and item.get("behavior_id") == behavior_id:
            target_beh = item
            break
    if target_beh is None:
        raise KeyError(f"Unknown behavior_id '{behavior_id}' in {behaviors_path}")

    app_obs = target_beh.get("app_observation")
    if not isinstance(app_obs, dict) or not str(app_obs.get("then_app") or "").strip():
        raise ValueError(f"Cannot reconcile '{behavior_id}': blind app observation is missing.")

    v1 = _norm_primary(judge1_verdict)
    v2 = _norm_primary(judge2_verdict)
    n1 = _validate_judge_note(judge1_note, "Judge #1")
    n2 = _validate_judge_note(judge2_note, "Judge #2")

    attempt_token = str(job_meta["attempt_token"])
    prev_review = dict(target_beh.get("review_state") or {})
    interaction_pairs = _load_sibling("interaction_pairs")

    judges_log = [
        {"judge_id": "judge_1", "verdict": v1, "note": n1},
        {"judge_id": "judge_2", "verdict": v2, "note": n2},
    ]

    if tiebreaker_verdict is None:
        if prev_review.get("attempt_token") == attempt_token and prev_review.get("tiebreaker_used"):
            raise ValueError(
                f"Behavior '{behavior_id}' already consumed its single tiebreaker for this capture; "
                "record a fresh capture and re-run prepare before re-judging."
            )
        if v1 == v2:
            final_status = v1
            note = n1
            agreed = True
            action = "recorded"
            new_review_state = {
                "attempt_token": attempt_token,
                "state": "final",
                "tiebreaker_used": False,
            }
        else:
            # Split decision: immediately invalidate any prior `implemented` status and emit tiebreaker prompt!
            judge_job_dir = str(job_meta.get("judge_job_dir") or os.path.join(resolved_jobs_root, "judges", job_meta["job_id"]))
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
            updated = interaction_pairs.record_behavior_verdict(
                behaviors_path,
                behavior_id=behavior_id,
                status="under_review",
                verdict_note="Initial judges split; awaiting single blind tiebreaker review.",
                judges=judges_log,
                review_state=split_review_state,
                _internal_verified_reconcile=True,
            )
            if map_path and os.path.isfile(map_path) and updated.get("pair_id"):
                interaction_pairs.aggregate_pair_verdict_onto_map(
                    map_path, behaviors_path, str(updated["pair_id"])
                )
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
                raise ValueError("Initial Judge #1 and Judge #2 verdicts cannot be altered during tiebreaker reconciliation.")

        vt = _norm_tiebreaker(tiebreaker_verdict)
        nt = _validate_judge_note(tiebreaker_note, "Tiebreaker Judge")
        judges_log.append({"judge_id": "judge_tiebreaker", "verdict": vt, "note": nt})
        agreed = False
        votes = [v1, v2, vt]
        if votes.count("implemented") >= 2:
            final_status = "implemented"
            note = nt
        elif votes.count("missing") >= 2:
            final_status = "missing"
            note = nt
        else:
            final_status = "unresolved"
            note = nt
        action = "recorded_after_tiebreaker"
        new_review_state = {
            "attempt_token": attempt_token,
            "state": "final",
            "tiebreaker_used": True,
        }

    updated = interaction_pairs.record_behavior_verdict(
        behaviors_path,
        behavior_id=behavior_id,
        status=final_status,
        verdict_note=note,
        judges=judges_log,
        review_state=new_review_state,
        _internal_verified_reconcile=True,
    )

    pair_id = updated.get("pair_id")
    if map_path and os.path.isfile(map_path) and pair_id:
        interaction_pairs.aggregate_pair_verdict_onto_map(map_path, behaviors_path, str(pair_id))

    return {
        "behavior_id": behavior_id,
        "agreed": agreed,
        "action": action,
        "final_status": final_status,
        "verdict_note": note,
        "judges": judges_log,
    }


def cmd_prepare(args: argparse.Namespace) -> int:
    res = prepare_pair_jobs(
        session_dir=args.session_dir,
        source_captures_dir=args.source_captures,
        app_run_dir=args.app_run_dir,
        app_captures_dir=args.app_captures,
        out_dir=args.out_dir,
        include_implemented=args.include_implemented,
        read_tool_name=args.read_tool,
    )
    print(json.dumps(res, indent=2))
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:
    behaviors_path = args.behaviors or os.path.join(args.session_dir, "behaviors.json")
    map_path = args.map or os.path.join(args.session_dir, "exploration_map.json")
    res = reconcile_two_judges(
        behaviors_path=behaviors_path,
        behavior_id=args.behavior_id,
        judge1_verdict=args.judge1_verdict,
        judge2_verdict=args.judge2_verdict,
        judge1_note=args.judge1_note,
        judge2_note=args.judge2_note,
        tiebreaker_verdict=args.tiebreaker_verdict,
        tiebreaker_note=args.tiebreaker_note,
        map_path=map_path if os.path.isfile(map_path) else None,
        jobs_root=args.jobs_dir,
    )
    print(json.dumps(res, indent=2))
    return 0 if res.get("action") != "rejudge_once" else 11


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build isolated blind observation + two-judge paired comparison jobs and reconcile verdicts."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_prep = sub.add_parser("prepare", help="Stage paired frames and generate blind observer + gated 2-judge prompts.")
    p_prep.add_argument("--session-dir", required=True)
    p_prep.add_argument("--source-captures", required=True, help="Directory holding source captures or native run-<N>.")
    p_prep.add_argument("--app-run-dir", default=None, help="Native ui-capture run-<N> directory.")
    p_prep.add_argument("--app-captures", default=None, help="Alternative directory of pre-captured app frames.")
    p_prep.add_argument("--out-dir", default=None)
    p_prep.add_argument("--include-implemented", action="store_true")
    p_prep.add_argument("--read-tool", default="read_file")
    p_prep.set_defaults(func=cmd_prepare)

    p_rec = sub.add_parser("reconcile", help="Reconcile Judge 1 and Judge 2 verdicts (exit 11 when re-judge needed).")
    p_rec.add_argument("--session-dir", default=".")
    p_rec.add_argument("--behaviors", default=None)
    p_rec.add_argument("--map", default=None)
    p_rec.add_argument("--jobs-dir", default=None)
    p_rec.add_argument("--behavior-id", required=True)
    p_rec.add_argument("--judge1-verdict", required=True)
    p_rec.add_argument("--judge1-note", default="")
    p_rec.add_argument("--judge2-verdict", required=True)
    p_rec.add_argument("--judge2-note", default="")
    p_rec.add_argument("--tiebreaker-verdict", default=None)
    p_rec.add_argument("--tiebreaker-note", default="")
    p_rec.set_defaults(func=cmd_reconcile)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
