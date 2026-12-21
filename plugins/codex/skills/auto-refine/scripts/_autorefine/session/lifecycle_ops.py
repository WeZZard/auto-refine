"""Session state mutations: bootstrap, start/record round, wave checkpoints, and deadline extension."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
from typing import Any
from zoneinfo import ZoneInfo

from _autorefine.common import (
    allocate_session_and_run,
    load_json,
    locked_file,
    parse_clock_or_iso,
    resolve_now,
    save_json,
)
from _autorefine.map import init_exploration_map, load_map, upsert_round
from _autorefine.session.brief_store import init_or_update_brief
from _autorefine.session.config_schema import (
    ensure_auto_refine_gitignore,
    validate_config_dict,
    write_active_session_pointer,
)
from _autorefine.session.pacing import evaluate_state
from _autorefine.session.source_lock import lock_source_artifact

WRAP_UP_EXIT_CODE = 10


def validate_policy_args(args: argparse.Namespace) -> tuple[ZoneInfo, dt.datetime]:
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


def build_initial_state(
    args: argparse.Namespace,
    state_path: str,
    *,
    allow_pending_config: bool = False,
) -> tuple[dict[str, Any], dt.datetime]:
    tz, now = validate_policy_args(args)
    config_path: str | None = None
    config_pending = False
    if args.config:
        if allow_pending_config and not os.path.isfile(args.config):
            config_path = os.path.relpath(os.path.abspath(args.config), os.path.dirname(os.path.abspath(state_path)))
            config_pending = True
        else:
            try:
                cfg = load_json(args.config)
            except (OSError, ValueError) as exc:
                raise SystemExit(f"Invalid or missing config at {args.config}: {exc}") from exc
            errors = validate_config_dict(cfg)
            if errors:
                raise SystemExit(f"Invalid config at {args.config}: {'; '.join(errors)}")
            config_path = os.path.relpath(os.path.abspath(args.config), os.path.dirname(os.path.abspath(state_path)))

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


def bootstrap_session_state(args: argparse.Namespace) -> dict[str, Any]:
    validate_policy_args(args)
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

    manifest = allocate_session_and_run(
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
        state, now = build_initial_state(args, state_path, allow_pending_config=allow_pending)
        save_json(state_path, state)
        ensure_auto_refine_gitignore(state_path)

        exploration_map_path: str | None = None
        if args.root_screen:
            exploration_map_path = os.path.join(session_dir, "exploration_map.json")
            init_exploration_map(
                map_path=exploration_map_path,
                session_id=session_id,
                app_name=product,
                platform=platform,
                root_screen=args.root_screen,
                root_title=args.root_title,
                discovery_sources=args.discovery_source or None,
            )

        brief_path: str | None = None
        if any(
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
        ):
            brief_path = os.path.join(session_dir, "brief.json")
            init_or_update_brief(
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
                lock_meta = lock_source_artifact(
                    session_dir=session_dir,
                    source_path=src_path,
                    kind=getattr(args, "source_kind", None) or "html_wireframe",
                    label=getattr(args, "source_label", None) or "",
                    self_reference=False,
                )
                brief_obj = load_json(brief_path)
                brief_obj["product_a"].update(
                    {
                        "locked_path": lock_meta["locked_path"],
                        "entry_path": lock_meta["entry_path"],
                        "sha256": lock_meta["sha256"],
                        "locked_at": lock_meta["locked_at"],
                    }
                )
                save_json(brief_path, brief_obj)
    except Exception:
        shutil.rmtree(session_dir, ignore_errors=True)
        raise

    write_active_session_pointer(state_path, now.isoformat())
    return {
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


def start_round_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    with locked_file(state_path):
        state = load_json(state_path)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        round_entry: dict[str, Any] = {"round_id": args.round_id, "wave": args.wave, "started_at": now.isoformat()}
        if getattr(args, "path_id", None):
            round_entry["path_id"] = str(args.path_id).strip()
        if getattr(args, "run_dir", None):
            round_entry["run_dir"] = str(args.run_dir).strip()
        state.setdefault("active_rounds", {})[args.round_id] = round_entry
        save_json(state_path, state)
    return {"state_path": os.path.abspath(state_path), **round_entry}


def record_round_state(state_path: str, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    audited_frames = [f.strip() for f in args.audited_frames.split(",") if f.strip()]
    if getattr(args, "validate_audited_frames", False):
        state_dir = os.path.dirname(os.path.abspath(state_path))
        missing = [
            ref
            for ref in audited_frames
            if not any(os.path.isfile(c) for c in (ref, os.path.join(state_dir, ref), os.path.abspath(ref)))
        ]
        if missing:
            return (2, {"valid": False, "missing_audited_frames": missing})

    with locked_file(state_path):
        state = load_json(state_path)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        rounds: list[dict[str, Any]] = state.setdefault("rounds", [])
        active_rounds = state.get("active_rounds")
        active_entry = active_rounds.pop(args.round_id, None) if isinstance(active_rounds, dict) else None

        resolved_dur = args.duration_sec
        if resolved_dur is None and isinstance(active_entry, dict) and active_entry.get("started_at"):
            try:
                elapsed = (now - parse_clock_or_iso(str(active_entry["started_at"]), tz, now)).total_seconds()
                if elapsed > 0.0:
                    resolved_dur = round(elapsed, 2)
            except ValueError:
                pass

        existing_idx = next((idx for idx, r in enumerate(rounds) if r.get("round_id") == args.round_id), None)
        prev = rounds[existing_idx] if existing_idx is not None else {}
        attempts = (int(prev.get("attempts") or 1) + 1) if existing_idx is not None else 1
        prev_total = prev.get("total_duration_sec") if prev.get("total_duration_sec") is not None else prev.get("duration_sec")
        total_dur = (
            (float(prev_total or 0.0) + float(resolved_dur))
            if (existing_idx is not None and resolved_dur is not None)
            else (float(resolved_dur) if resolved_dur is not None else (float(prev_total) if prev_total is not None else None))
        )

        resolved_pid = (
            str(args.path_id).strip()
            if getattr(args, "path_id", None) and str(args.path_id).strip()
            else str((active_entry or {}).get("path_id") or prev.get("path_id") or "").strip()
        )
        resolved_rdir = (
            str(args.run_dir).strip()
            if getattr(args, "run_dir", None) and str(args.run_dir).strip()
            else str((active_entry or {}).get("run_dir") or prev.get("run_dir") or "").strip()
        )
        defect_ids = [d.strip() for d in str(getattr(args, "defect_ids", "") or "").split(",") if d.strip()]
        if not defect_ids and isinstance(prev.get("defect_ids"), list):
            defect_ids = [str(d).strip() for d in prev["defect_ids"] if str(d).strip()]

        entry: dict[str, Any] = {
            "round_id": args.round_id,
            "wave": args.wave,
            "status": args.status,
            "attempts": attempts,
            "duration_sec": resolved_dur,
            "total_duration_sec": total_dur,
            "audited_frames": audited_frames,
            "notes": args.notes,
            "recorded_at": now.isoformat(),
        }
        if resolved_pid:
            entry["path_id"] = resolved_pid
        if resolved_rdir:
            entry["run_dir"] = resolved_rdir
        if defect_ids:
            entry["defect_ids"] = defect_ids

        if existing_idx is not None:
            rounds[existing_idx] = entry
        else:
            rounds.append(entry)
        save_json(state_path, state)

    sdir = os.path.dirname(os.path.abspath(state_path))
    map_path = os.path.join(sdir, "exploration_map.json")
    if os.path.isfile(map_path):
        try:
            known_pids = {str(p.get("path_id") or "") for p in (load_map(map_path).get("paths") or []) if isinstance(p, dict)}
            upsert_round(
                map_path=map_path,
                round_id=args.round_id,
                wave=args.wave,
                path_id=resolved_pid if resolved_pid in known_pids else None,
                status=args.status,
                duration_sec=total_dur if total_dur is not None else resolved_dur,
                run_dir=resolved_rdir or None,
                defect_ids=defect_ids or None,
                notes=args.notes or None,
                recorded_at=now.isoformat(),
            )
        except Exception:
            pass
    return (0, evaluate_state(state, args.now, for_wave=True, session_dir=sdir))


def record_wave_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    with locked_file(state_path):
        state = load_json(state_path)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        waves: list[dict[str, Any]] = state.setdefault("waves", [])
        entry = {
            "wave": args.wave,
            "commit": args.commit,
            "rounds": [r.strip() for r in args.rounds.split(",") if r.strip()],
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
    return evaluate_state(state, args.now, for_wave=True, session_dir=os.path.dirname(os.path.abspath(state_path)))


def extend_session_state(state_path: str, args: argparse.Namespace) -> dict[str, Any]:
    if not args.until and args.hours is None and args.add_rounds is None:
        raise SystemExit("extend requires at least one of --until, --hours, or --add-rounds")

    with locked_file(state_path):
        state = load_json(state_path)
        tz = ZoneInfo(state.get("timezone") or "UTC")
        now = resolve_now(args.now, tz)
        stored_buf = state.get("buffer_minutes")
        buf_min = args.buffer_minutes if args.buffer_minutes is not None else (int(stored_buf) if stored_buf is not None else 20)
        if buf_min < 0:
            raise SystemExit("--buffer-minutes must be >= 0")

        if args.until or args.hours is not None:
            old_iso = state.get("deadline")
            old_utc = dt.datetime.fromisoformat(old_iso).astimezone(dt.timezone.utc) if old_iso else None
            if args.until:
                new_deadline = parse_clock_or_iso(args.until, tz, now)
                new_utc = new_deadline.astimezone(dt.timezone.utc)
                if old_utc is not None and new_utc < old_utc:
                    raise SystemExit(
                        f"Refusing to shrink existing deadline ({old_iso}) to earlier time ({new_deadline.isoformat()})."
                    )
            else:
                if float(args.hours) <= 0:
                    raise SystemExit("--hours must be > 0")
                now_utc = now.astimezone(dt.timezone.utc)
                base_utc = old_utc if (old_utc and old_utc >= now_utc) else now_utc
                new_utc = base_utc + dt.timedelta(seconds=round(float(args.hours) * 3600.0))
                new_deadline = new_utc.astimezone(tz)

            state["deadline"] = new_deadline.isoformat()
            state["cutoff"] = (new_utc - dt.timedelta(minutes=buf_min)).astimezone(tz).isoformat()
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
    return evaluate_state(state, args.now, for_wave=True, session_dir=os.path.dirname(os.path.abspath(state_path)))
