"""Per-round history reconstruction across `state.json`, `exploration_map.json`, and `run-<N>` tokens."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import Any

_RUN_TOKEN_RE = re.compile(r"(?:^|[/\\])(run-[1-9][0-9]*)(?:$|[/\\])", re.IGNORECASE)
_RUN_INLINE_RE = re.compile(r"\b(run-[1-9][0-9]*)\b", re.IGNORECASE)


def extract_run_tokens(*values: Any) -> list[str]:
    """Extract normalized `run-<N>` tokens from frame/video/run_dir strings."""
    found: list[str] = []
    for raw in values:
        if not raw:
            continue
        text = str(raw).strip()
        if not text:
            continue
        for regex in (_RUN_TOKEN_RE, _RUN_INLINE_RE):
            for match in regex.finditer(text):
                tok = match.group(1).lower()
                if tok not in found:
                    found.append(tok)
    return found


def run_token_number(tok: str) -> int:
    m = re.match(r"^run-([1-9][0-9]*)$", tok)
    return int(m.group(1)) if m else 0


def parse_iso_utc(raw: Any) -> dt.datetime | None:
    """Parse an ISO-8601 timestamp into an aware UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return parsed.replace(tzinfo=dt.timezone.utc) if parsed.tzinfo is None else parsed.astimezone(dt.timezone.utc)


def normalize_report_round_status(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if s in ("pass", "passed"):
        return "passed"
    if s in ("fail", "failed"):
        return "failed"
    if s in ("in_progress", "deferred"):
        return s
    return "passed"


def reconstruct_session_rounds(
    session_dir: str,
    raw_map: dict[str, Any],
    packaged_paths: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Reconstruct per-round isolated metadata across `state.json` and `exploration_map.json`."""
    state_data: dict[str, Any] = {}
    state_path = os.path.join(session_dir, "state.json")
    if os.path.isfile(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                state_data = loaded
        except (OSError, ValueError):
            state_data = {}

    wave_commits: dict[int, str] = {}
    round_to_wave: dict[str, int] = {}
    for w_entry in state_data.get("waves") or []:
        if isinstance(w_entry, dict):
            w_num = w_entry.get("wave")
            if isinstance(w_num, int) and w_num > 0:
                wave_commits[w_num] = str(w_entry.get("commit") or "").strip()
                for rid in w_entry.get("rounds") or []:
                    r_clean = str(rid or "").strip()
                    if r_clean and r_clean not in round_to_wave:
                        round_to_wave[r_clean] = w_num

    known_pids = {p["path_id"] for p in packaged_paths}
    round_map: dict[str, dict[str, Any]] = {}

    def _ensure_round_rec(rid: str) -> dict[str, Any]:
        if rid not in round_map:
            round_map[rid] = {
                "round_id": rid,
                "round_index": None,
                "wave": round_to_wave.get(rid),
                "status": "passed",
                "duration_sec": None,
                "recorded_at": "",
                "notes": "",
                "path_ids": [],
                "defect_ids": [],
                "run_tokens": [],
            }
        return round_map[rid]

    for sr in state_data.get("rounds") or []:
        if not isinstance(sr, dict):
            continue
        rid = str(sr.get("round_id") or "").strip()
        if not rid:
            continue
        rec = _ensure_round_rec(rid)
        if isinstance(sr.get("wave"), int) and sr["wave"] > 0:
            rec["wave"] = sr["wave"]
        rec["status"] = normalize_report_round_status(sr.get("status"))
        dur = sr.get("total_duration_sec") if sr.get("total_duration_sec") is not None else sr.get("duration_sec")
        if dur is not None:
            try:
                rec["duration_sec"] = round(float(dur), 2)
            except (TypeError, ValueError):
                pass
        if sr.get("recorded_at"):
            rec["recorded_at"] = str(sr["recorded_at"]).strip()
        if sr.get("notes"):
            rec["notes"] = str(sr["notes"]).strip()
        spid = str(sr.get("path_id") or "").strip()
        if spid and spid in known_pids and spid not in rec["path_ids"]:
            rec["path_ids"].append(spid)
        for did in sr.get("defect_ids") or []:
            dclean = str(did or "").strip()
            if dclean and dclean not in rec["defect_ids"]:
                rec["defect_ids"].append(dclean)
        for tok in extract_run_tokens(*(sr.get("audited_frames") or []), sr.get("run_dir")):
            if tok not in rec["run_tokens"]:
                rec["run_tokens"].append(tok)

    for mr in raw_map.get("rounds") or []:
        if not isinstance(mr, dict):
            continue
        rid = str(mr.get("round_id") or "").strip()
        if not rid:
            continue
        rec = _ensure_round_rec(rid)
        if isinstance(mr.get("round_index"), int) and mr["round_index"] > 0:
            rec["round_index"] = mr["round_index"]
        if isinstance(mr.get("wave"), int) and mr["wave"] > 0:
            rec["wave"] = mr["wave"]
        if mr.get("status"):
            rec["status"] = normalize_report_round_status(mr.get("status"))
        if mr.get("duration_sec") is not None and rec["duration_sec"] is None:
            try:
                rec["duration_sec"] = round(float(mr["duration_sec"]), 2)
            except (TypeError, ValueError):
                pass
        if mr.get("recorded_at") and not rec["recorded_at"]:
            rec["recorded_at"] = str(mr["recorded_at"]).strip()
        if mr.get("notes") and not rec["notes"]:
            rec["notes"] = str(mr["notes"]).strip()
        for cand_pid in [mr.get("path_id"), *(mr.get("path_ids") or [])]:
            cp = str(cand_pid or "").strip()
            if cp and cp in known_pids and cp not in rec["path_ids"]:
                rec["path_ids"].append(cp)
        for did in mr.get("defect_ids") or []:
            dclean = str(did or "").strip()
            if dclean and dclean not in rec["defect_ids"]:
                rec["defect_ids"].append(dclean)
        for tok in extract_run_tokens(mr.get("run_dir")):
            if tok not in rec["run_tokens"]:
                rec["run_tokens"].append(tok)

    raw_paths = raw_map.get("paths") or []
    for rp in raw_paths:
        if not isinstance(rp, dict):
            continue
        rpid = str(rp.get("path_id") or "").strip()
        for snap_key in ("baseline", "final"):
            snap = rp.get(snap_key)
            if isinstance(snap, dict) and str(snap.get("round_id") or "").strip():
                rec = _ensure_round_rec(str(snap["round_id"]).strip())
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)
        for rd in rp.get("defects") or []:
            if isinstance(rd, dict) and str(rd.get("round_id") or "").strip():
                rec = _ensure_round_rec(str(rd["round_id"]).strip())
                if isinstance(rd.get("wave"), int) and rd["wave"] > 0 and not rec["wave"]:
                    rec["wave"] = rd["wave"]
                if rpid in known_pids and rpid not in rec["path_ids"]:
                    rec["path_ids"].append(rpid)

    raw_path_by_id = {str(rp.get("path_id") or ""): rp for rp in raw_paths if isinstance(rp, dict) and rp.get("path_id")}
    pkg_path_by_id = {p["path_id"]: p for p in packaged_paths}

    if not round_map:
        defect_run_nums: list[int] = []
        for rp in raw_paths:
            if not isinstance(rp, dict):
                continue
            for rd in rp.get("defects") or []:
                if isinstance(rd, dict):
                    a_obj, b_obj = rd.get("after") or {}, rd.get("before") or {}
                    toks = extract_run_tokens(
                        a_obj.get("frame"), a_obj.get("video"), a_obj.get("run_dir"),
                        b_obj.get("frame"), b_obj.get("video"), b_obj.get("run_dir"),
                    )
                    if toks:
                        defect_run_nums.append(run_token_number(toks[0]))

        distinct_runs = sorted({n for n in defect_run_nums if n > 0})
        if len(distinct_runs) >= 2:
            for idx, rnum in enumerate(distinct_runs, start=1):
                rec = _ensure_round_rec(f"round_{idx:02d}")
                rec["round_index"] = idx
                rec["run_tokens"].append(f"run-{rnum}")
            rounds_explicit = True
        else:
            out_rounds: list[dict[str, Any]] = []
            for idx, pkg_p in enumerate(packaged_paths, start=1):
                rid, label = f"round_{idx:02d}", f"Round {idx}"
                d_keys: list[str] = []
                fixed_cnt = 0
                for pkg_d in pkg_p.get("defects") or []:
                    pkg_d.update(round_id=rid, round_index=idx, round_label=label)
                    d_keys.append(f"{pkg_p['path_id']}::{pkg_d['defect_id']}")
                    if pkg_d.get("status") == "fixed":
                        fixed_cnt += 1
                out_rounds.append(
                    {
                        "round_id": rid,
                        "round_index": idx,
                        "label": label,
                        "wave": None,
                        "commit": "",
                        "status": pkg_p.get("status") if pkg_p.get("status") in ("passed", "in_progress", "deferred") else "passed",
                        "duration_sec": None,
                        "recorded_at": "",
                        "notes": "",
                        "path_ids": [pkg_p["path_id"]],
                        "primary_path_id": pkg_p["path_id"],
                        "defect_ids": [k.split("::", 1)[1] for k in d_keys if "::" in k],
                        "defect_keys": d_keys,
                        "defects_total": len(d_keys),
                        "defects_fixed": fixed_cnt,
                        "refined": len(d_keys) > 0,
                        "run_dirs": [],
                    }
                )
            return (out_rounds, len(out_rounds) > 1)
    else:
        rounds_explicit = True

    round_list = list(round_map.values())
    for pos, rec in enumerate(round_list, start=1):
        if not rec["round_index"]:
            m_num = re.search(r"0*([1-9][0-9]*)$", rec["round_id"])
            rec["round_index"] = int(m_num.group(1)) if m_num else pos
        rec["_recorded_dt"] = parse_iso_utc(rec.get("recorded_at"))
        rec["defect_keys"] = []

    dated_rounds = sorted([r for r in round_list if r["_recorded_dt"] is not None], key=lambda r: r["_recorded_dt"])

    for pkg_p in packaged_paths:
        pid = pkg_p["path_id"]
        rp = raw_path_by_id.get(pid) or {}
        raw_defects_by_id = {
            str(rd.get("defect_id") or ""): rd
            for rd in (rp.get("defects") or [])
            if isinstance(rd, dict) and rd.get("defect_id")
        }
        for pkg_d in pkg_p.get("defects") or []:
            did = pkg_d["defect_id"]
            rd = raw_defects_by_id.get(did) or {}
            chosen: dict[str, Any] | None = None

            explicit_rid = str(rd.get("round_id") or pkg_d.get("round_id") or "").strip()
            if explicit_rid and explicit_rid in round_map:
                chosen = round_map[explicit_rid]
            if chosen is None:
                chosen = next((c for c in round_list if did in c["defect_ids"] and (not c["path_ids"] or pid in c["path_ids"])), None)
                if chosen is None:
                    chosen = next((c for c in round_list if did in c["defect_ids"]), None)
            if chosen is None:
                a_obj, b_obj = rd.get("after") or {}, rd.get("before") or {}
                for tok_set in (
                    set(extract_run_tokens(a_obj.get("frame"), a_obj.get("video"), a_obj.get("run_dir"))),
                    set(extract_run_tokens(b_obj.get("frame"), b_obj.get("video"), b_obj.get("run_dir"))),
                ):
                    if tok_set:
                        matches = [c for c in round_list if tok_set.intersection(c["run_tokens"])]
                        if matches:
                            pid_matches = [c for c in matches if pid in c["path_ids"]]
                            chosen = pid_matches[0] if pid_matches else matches[0]
                            break
            if chosen is None and dated_rounds:
                d_dt = parse_iso_utc(rd.get("updated_at") or rd.get("created_at"))
                if d_dt is not None:
                    tol = dt.timedelta(seconds=15)
                    chosen = next((c for c in dated_rounds if d_dt <= c["_recorded_dt"] + tol), dated_rounds[-1])
            if chosen is None:
                chosen = next((c for c in round_list if pid in c["path_ids"]), round_list[-1] if round_list else None)

            if chosen is not None:
                d_key = f"{pid}::{did}"
                if d_key not in chosen["defect_keys"]:
                    chosen["defect_keys"].append(d_key)
                if pid not in chosen["path_ids"]:
                    chosen["path_ids"].append(pid)
                pkg_d["round_id"] = chosen["round_id"]

    for idx, rec in enumerate(round_list):
        if rec["path_ids"]:
            continue
        r_toks = set(rec["run_tokens"])
        if r_toks:
            for pid, rp in raw_path_by_id.items():
                b_snap, f_snap = rp.get("baseline") or {}, rp.get("final") or {}
                p_toks = set(
                    extract_run_tokens(
                        b_snap.get("run_dir"), b_snap.get("overview_frame"),
                        f_snap.get("run_dir"), f_snap.get("overview_frame"),
                    )
                )
                if r_toks.intersection(p_toks) and pid not in rec["path_ids"]:
                    rec["path_ids"].append(pid)
        if not rec["path_ids"] and rec["notes"]:
            notes_low = rec["notes"].lower()
            for pkg_item in packaged_paths:
                cand_id = pkg_item["path_id"]
                if cand_id.lower() in notes_low and cand_id not in rec["path_ids"]:
                    rec["path_ids"].append(cand_id)
        if not rec["path_ids"] and rec["_recorded_dt"] is not None:
            prev_dt = round_list[idx - 1]["_recorded_dt"] if idx > 0 else None
            upper_dt = rec["_recorded_dt"] + dt.timedelta(seconds=15)
            for pid, rp in raw_path_by_id.items():
                for snap_key in ("baseline", "final"):
                    snap_dt = parse_iso_utc((rp.get(snap_key) or {}).get("recorded_at"))
                    if snap_dt is not None and snap_dt <= upper_dt and (prev_dt is None or snap_dt > prev_dt):
                        if pid not in rec["path_ids"]:
                            rec["path_ids"].append(pid)
        if not rec["path_ids"] and len(packaged_paths) == 1:
            rec["path_ids"].append(packaged_paths[0]["path_id"])

    defect_lookup = {f"{p['path_id']}::{d['defect_id']}": d for p in packaged_paths for d in (p.get("defects") or [])}
    used_indices: set[int] = set()
    packaged_rounds: list[dict[str, Any]] = []
    for seq_num, rec in enumerate(round_list, start=1):
        r_idx = int(rec["round_index"] or seq_num)
        if r_idx in used_indices:
            r_idx = seq_num
        used_indices.add(r_idx)
        label = f"Round {r_idx}"
        w_num = rec["wave"] if isinstance(rec.get("wave"), int) else None
        commit_sha = wave_commits.get(w_num, "") if w_num is not None else ""

        fixed_cnt = 0
        for d_key in rec["defect_keys"]:
            d_obj = defect_lookup.get(d_key)
            if d_obj is not None:
                d_obj.update(round_id=rec["round_id"], round_index=r_idx, round_label=label)
                if w_num is not None and d_obj.get("wave") is None:
                    d_obj["wave"] = w_num
                if d_obj.get("status") == "fixed":
                    fixed_cnt += 1

        primary_pid = rec["path_ids"][0] if rec["path_ids"] else (packaged_paths[0]["path_id"] if packaged_paths else "")
        packaged_rounds.append(
            {
                "round_id": rec["round_id"],
                "round_index": r_idx,
                "label": label,
                "wave": w_num,
                "commit": commit_sha,
                "status": rec["status"],
                "duration_sec": rec["duration_sec"],
                "recorded_at": rec["recorded_at"],
                "notes": rec["notes"],
                "path_ids": list(rec["path_ids"]),
                "primary_path_id": primary_pid if primary_pid in pkg_path_by_id else "",
                "defect_ids": [k.split("::", 1)[1] for k in rec["defect_keys"] if "::" in k],
                "defect_keys": list(rec["defect_keys"]),
                "defects_total": len(rec["defect_keys"]),
                "defects_fixed": fixed_cnt,
                "refined": len(rec["defect_keys"]) > 0,
                "run_dirs": list(rec["run_tokens"]),
            }
        )

    return (packaged_rounds, rounds_explicit)
