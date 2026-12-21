"""Prototype re-sync: compare source captures and behaviors across sessions and carry divergences forward."""

from __future__ import annotations

import hashlib
import os
from typing import Any

from _autorefine.common import load_json, save_json, sha256_file, utc_now_iso
from _autorefine.ledger import init_behaviors_file
from _autorefine.map import aggregate_pair_verdict_onto_map


def compute_scenario_capture_fingerprints(capture_dir: str) -> dict[str, str]:
    """Compute deterministic per-scenario SHA-256 fingerprints from a source capture directory."""
    root = os.path.abspath(capture_dir)
    if not os.path.isdir(root):
        return {}

    per_scenario: dict[str, list[tuple[str, str]]] = {}
    slices_root = os.path.join(root, "slices")
    if os.path.isdir(slices_root) and os.path.isfile(os.path.join(root, "run_manifest.json")):
        for sid in sorted(os.listdir(slices_root)):
            sdir = os.path.join(slices_root, sid)
            if not os.path.isdir(sdir):
                continue
            for dirpath, _, filenames in os.walk(sdir):
                for fn in sorted(filenames):
                    if fn.endswith(".png"):
                        fp = os.path.join(dirpath, fn)
                        rel = os.path.relpath(fp, sdir).replace(os.sep, "/")
                        per_scenario.setdefault(sid, []).append((rel, sha256_file(fp)))
    else:
        for entry in sorted(os.listdir(root)):
            full = os.path.join(root, entry)
            if os.path.isfile(full):
                stem, ext = os.path.splitext(entry)
                if ext.lower() in (".png", ".txt", ".json") and stem != "inventory":
                    per_scenario.setdefault(stem, []).append((entry, sha256_file(full)))
            elif os.path.isdir(full):
                sid = entry
                for dirpath, _, filenames in os.walk(full):
                    for fn in sorted(filenames):
                        if fn in (".DS_Store", "input_events.jsonl"):
                            continue
                        fp = os.path.join(dirpath, fn)
                        rel = os.path.relpath(fp, full).replace(os.sep, "/")
                        per_scenario.setdefault(sid, []).append((rel, sha256_file(fp)))

    out: dict[str, str] = {}
    for sid, items in sorted(per_scenario.items()):
        h = hashlib.sha256()
        for rel, digest in sorted(items):
            h.update(f"{rel}\0{digest}\n".encode("utf-8"))
        out[sid] = h.hexdigest()
    return out


def sync_from_previous_session(
    *,
    prev_behaviors_path: str,
    curr_behaviors_path: str,
    prev_capture_dir: str | None = None,
    curr_capture_dir: str | None = None,
    prev_map_path: str | None = None,
    curr_map_path: str | None = None,
) -> dict[str, Any]:
    """Compare previous vs. current captures/behaviors and carry unchanged verdicts + divergences."""
    if not os.path.isfile(prev_behaviors_path):
        raise FileNotFoundError(f"Previous behaviors file not found: {prev_behaviors_path}")

    if prev_capture_dir is not None or curr_capture_dir is not None:
        if not prev_capture_dir or not os.path.isdir(prev_capture_dir):
            raise FileNotFoundError(f"Previous capture directory does not exist: {prev_capture_dir}")
        if not curr_capture_dir or not os.path.isdir(curr_capture_dir):
            raise FileNotFoundError(f"Current capture directory does not exist: {curr_capture_dir}")

    prev_b_data = load_json(prev_behaviors_path)
    curr_b_data = (
        load_json(curr_behaviors_path)
        if os.path.isfile(curr_behaviors_path)
        else init_behaviors_file(curr_behaviors_path)
    )

    prev_cap_fp = compute_scenario_capture_fingerprints(prev_capture_dir) if prev_capture_dir else {}
    curr_cap_fp = compute_scenario_capture_fingerprints(curr_capture_dir) if curr_capture_dir else {}
    has_capture_comparison = bool(prev_capture_dir and curr_capture_dir)
    if has_capture_comparison and (not prev_cap_fp or not curr_cap_fp):
        if (prev_b_data.get("behaviors") or []) or (curr_b_data.get("behaviors") or []):
            raise ValueError(
                "Capture directories contain zero scenario fingerprints; refusing to carry verdicts without capture evidence."
            )

    changed_scenarios: set[str] = set()
    unchanged_scenarios: set[str] = set()
    for sid in sorted(set(prev_cap_fp) | set(curr_cap_fp)):
        if sid in prev_cap_fp and sid in curr_cap_fp and prev_cap_fp[sid] == curr_cap_fp[sid]:
            unchanged_scenarios.add(sid)
        else:
            changed_scenarios.add(sid)

    prev_by_id = {
        str(b["behavior_id"]): b
        for b in (prev_b_data.get("behaviors") or [])
        if isinstance(b, dict) and b.get("behavior_id")
    }
    curr_by_id = {
        str(b["behavior_id"]): b
        for b in (curr_b_data.get("behaviors") or [])
        if isinstance(b, dict) and b.get("behavior_id")
    }

    carried_behaviors: list[str] = []
    reopened_behaviors: list[str] = []
    added_behaviors: list[str] = []
    removed_behaviors = sorted(set(prev_by_id) - set(curr_by_id))

    now = utc_now_iso()
    prev_session_name = os.path.basename(os.path.dirname(os.path.abspath(prev_behaviors_path)))

    for bid, curr_b in curr_by_id.items():
        if bid not in prev_by_id:
            curr_b["status"] = "pending"
            curr_b["verdict_note"] = ""
            curr_b["judges"] = []
            curr_b["annotations"] = []
            curr_b["app_observation"] = None
            curr_b.pop("carried_from_session", None)
            curr_b.pop("review_state", None)
            added_behaviors.append(bid)
            continue

        prev_b = prev_by_id[bid]
        sid = str(curr_b.get("scenario_id") or "")
        prev_fp = str((prev_b.get("source_evidence") or {}).get("fingerprint") or "")
        curr_fp = str((curr_b.get("source_evidence") or {}).get("fingerprint") or "")
        scenario_verified_unchanged = has_capture_comparison and (
            sid in unchanged_scenarios or sid.replace("_", "-") in unchanged_scenarios
        )
        behavior_changed = bool(prev_fp and curr_fp and prev_fp != curr_fp) or (
            curr_b.get("then_source") != prev_b.get("then_source")
            or curr_b.get("when") != prev_b.get("when")
            or curr_b.get("given") != prev_b.get("given")
        )

        if scenario_verified_unchanged and not behavior_changed and prev_b.get("status") == "implemented":
            curr_b["status"] = "implemented"
            curr_b["verdict_note"] = prev_b.get("verdict_note") or "Carried over unchanged from previous session."
            curr_b["judges"] = list(prev_b.get("judges") or [])
            curr_b["annotations"] = list(prev_b.get("annotations") or [])
            curr_b["app_observation"] = prev_b.get("app_observation")
            curr_b["carried_from_session"] = prev_session_name
            curr_b["updated_at"] = now
            carried_behaviors.append(bid)
        else:
            curr_b["status"] = "pending"
            curr_b["verdict_note"] = ""
            curr_b["judges"] = []
            curr_b["annotations"] = []
            curr_b["app_observation"] = None
            curr_b.pop("carried_from_session", None)
            curr_b.pop("review_state", None)
            curr_b["updated_at"] = now
            reopened_behaviors.append(bid)

    curr_b_data["updated_at"] = now
    save_json(curr_behaviors_path, curr_b_data)

    carried_divergences: list[dict[str, Any]] = []
    overlapping_divergences: list[dict[str, Any]] = []
    if prev_map_path and os.path.isfile(prev_map_path):
        prev_map = load_json(prev_map_path)
        prev_divs = [d for d in (prev_map.get("divergences") or []) if isinstance(d, dict)]
        carried_divergences = list(prev_divs)
        touched_scenarios = (
            changed_scenarios
            | {str(curr_by_id[b].get("scenario_id") or "") for b in reopened_behaviors if b in curr_by_id}
            | {str(curr_by_id[b].get("scenario_id") or "") for b in added_behaviors if b in curr_by_id}
        )
        overlapping_divergences = [
            div for div in prev_divs if str(div.get("scenario_id") or "") in touched_scenarios
        ]

        if prev_divs:
            curr_anchor_dir = os.path.dirname(os.path.abspath(curr_map_path or curr_behaviors_path))
            save_json(
                os.path.join(curr_anchor_dir, "carried_divergences.json"),
                {"previous_session": prev_session_name, "saved_at": now, "divergences": prev_divs},
            )

        if curr_map_path and os.path.isfile(curr_map_path):
            curr_map = load_json(curr_map_path)
            if prev_divs:
                existing_divs = {
                    str(d.get("divergence_id")): d
                    for d in (curr_map.get("divergences") or [])
                    if isinstance(d, dict) and d.get("divergence_id")
                }
                for div in prev_divs:
                    did = str(div.get("divergence_id") or "")
                    if did and did not in existing_divs:
                        existing_divs[did] = div
                curr_map["divergences"] = list(existing_divs.values())
                save_json(curr_map_path, curr_map)
            aggregate_pair_verdict_onto_map(curr_map_path, curr_behaviors_path)

    return {
        "previous_session": prev_session_name,
        "changed_scenarios": sorted(changed_scenarios),
        "unchanged_scenarios": sorted(unchanged_scenarios),
        "carried_implemented_behaviors": sorted(carried_behaviors),
        "reopened_behaviors": sorted(reopened_behaviors),
        "added_behaviors": sorted(added_behaviors),
        "removed_behaviors": removed_behaviors,
        "carried_divergences_count": len(carried_divergences),
        "divergences_on_changed_scenarios": overlapping_divergences,
    }
