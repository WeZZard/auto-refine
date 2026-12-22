"""Frame discovery and staging for source capture directories and native `ui-capture` run directories."""

from __future__ import annotations

import glob
import os
import re
from typing import Any

from _autorefine.capture.single_app_slicer import is_failed_manifest_case
from _autorefine.common import load_json, slug_variants


def _parse_ms_from_filename(filename: str) -> int | None:
    base = os.path.basename(filename)
    m = re.search(r"t_(\d+)ms\.png$", base)
    if m:
        return int(m.group(1))
    m2 = re.search(r"([+-]?\d+)ms\.png$", base)
    if m2:
        return int(m2.group(1))
    return None


def label_for_interaction_frame(filename: str) -> str:
    base = os.path.basename(filename)
    if base == "before.png":
        return "before"
    if base == "settled.png":
        return "settled"
    ms = _parse_ms_from_filename(base)
    if ms is not None:
        return f"{ms:+d}ms"
    return os.path.splitext(base)[0]


def read_folder_frames(folder: str) -> list[tuple[str, str]]:
    """Read ordered frames from an interaction capture folder, honoring `motion.json["frames"]` first."""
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
                    out.append((label_for_interaction_frame(fp), fp))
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
        out.append((label_for_interaction_frame(sp), sp))
    if os.path.isfile(settled_p):
        out.append(("settled", settled_p))
    return out


def is_native_run_dir(root: str) -> bool:
    abs_r = os.path.abspath(root)
    return os.path.isfile(os.path.join(abs_r, "run_manifest.json")) or (
        os.path.isdir(os.path.join(abs_r, "cases")) and os.path.isdir(os.path.join(abs_r, "slices"))
    )


def resolve_native_case_id(run_abs: str, scenario_id: str, pair_id: str | None = None) -> str | None:
    """Resolve a scenario/pair identifier strictly from `run_manifest.json`, rejecting failed or unverified cases."""
    candidates = slug_variants(pair_id) + slug_variants(scenario_id)
    cand_set = set(candidates)

    manifest_path = os.path.join(run_abs, "run_manifest.json")
    if not os.path.isfile(manifest_path):
        return None

    manifest = load_json(manifest_path)
    for item in manifest.get("cases") or []:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("case_id") or "")
        raw_cid = str(item.get("raw_case_id") or "")
        item_keys = set(slug_variants(cid) + slug_variants(raw_cid))
        if item_keys & cand_set:
            if is_failed_manifest_case(item):
                raise ValueError(
                    f"Refusing to audit failed capture case '{cid}' "
                    f"(reason: {item.get('failure_reason') or item.get('status') or item.get('exit_code')})."
                )
            if item.get("integrity_verified") is not True:
                raise ValueError(
                    f"Refusing to audit unverified capture case '{cid}' "
                    "(run verify_capture_integrity.py check-inputs and check-stale first)."
                )
            return cid
    return None


def collect_native_run_frames(
    run_dir: str,
    scenario_id: str,
    pair_id: str | None = None,
    pre_input_ms: int = 80,
    max_window_ms: int | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Collect timed sliced frames from a native `ui-capture` `run-<N>/` directory."""
    run_abs = os.path.abspath(run_dir)
    resolved_cid = resolve_native_case_id(run_abs, scenario_id, pair_id=pair_id)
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
                    import json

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


def collect_capture_dir_frames(
    capture_root: str,
    scenario_id: str,
    input_id: str | None = None,
) -> list[tuple[str, str]]:
    """Locate frames in `<root>/<scenario>/<input>/`, `<root>/<scenario>.png`, or a native `run-<N>/`."""
    root = os.path.abspath(capture_root)
    if is_native_run_dir(root):
        frames, _ = collect_native_run_frames(root, scenario_id, pair_id=input_id)
        return frames

    sc_variants = slug_variants(scenario_id)
    in_variants = slug_variants(input_id)

    if in_variants:
        for sc in sc_variants:
            for inp in in_variants:
                frames = read_folder_frames(os.path.join(root, sc, inp))
                if frames:
                    return frames
        for inp in in_variants:
            frames = read_folder_frames(os.path.join(root, inp))
            if frames:
                return frames

    for sc in sc_variants:
        sc_dir = os.path.join(root, sc)
        if os.path.isdir(sc_dir):
            direct = read_folder_frames(sc_dir)
            if direct:
                return direct
            subdirs = [
                os.path.join(sc_dir, d)
                for d in sorted(os.listdir(sc_dir))
                if os.path.isdir(os.path.join(sc_dir, d))
            ]
            if in_variants:
                continue
            if len(subdirs) == 1:
                single = read_folder_frames(subdirs[0])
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
