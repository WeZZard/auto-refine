"""Command-line interface for project config, stop-condition pacing, and session checkpoints."""

from __future__ import annotations

import argparse
import json
import os
import sys

from _autorefine.common import load_json, save_json
from _autorefine.session import (
    SessionIntegrityError,
    WRAP_UP_EXIT_CODE,
    bootstrap_session_state,
    build_initial_state,
    clear_pending_config_for_sessions,
    ensure_auto_refine_gitignore,
    evaluate_state,
    extend_session_state,
    init_config_payload,
    record_round_state,
    record_wave_state,
    resolve_active_session_state_path,
    resolve_config_path_for_status,
    start_round_state,
    validate_config_dict,
    write_active_session_pointer,
)
from _autorefine.workflows import InvalidMapError, finalize_session


def _resolve_state_path(args: argparse.Namespace) -> str:
    if getattr(args, "state", None):
        return str(args.state)
    if getattr(args, "session_dir", None):
        return os.path.join(str(args.session_dir), "state.json")
    active = resolve_active_session_state_path()
    if active:
        return active
    raise SystemExit("Either --state/--state-file, --session-dir, or an active .auto-refine session must be present")


def cmd_init_config(args: argparse.Namespace) -> int:
    cfg = init_config_payload(
        app_name=args.app_name,
        platform=args.platform,
        target_devices=args.target_devices,
        hig_standard=args.hig_standard,
        principles=args.principle,
        auditor_model=args.auditor_model,
        auditor_reasoning_effort=args.auditor_reasoning_effort,
        record_command=args.record_command,
        ui_test_command=args.ui_test_command,
        full_test_command=args.full_test_command,
        static_check_command=args.static_check_command,
        deploy_command=args.deploy_command,
        ledger_path=args.ledger_path,
        ledger_target=args.ledger_target,
    )
    errors = validate_config_dict(cfg)
    if errors:
        print(json.dumps({"valid": False, "errors": errors}, indent=2), file=sys.stderr)
        return 1
    save_json(args.config, cfg)
    ensure_auto_refine_gitignore(args.config)
    clear_pending_config_for_sessions(args.config)
    print(json.dumps({"valid": True, "config": os.path.abspath(args.config), **cfg}, indent=2))
    return 0


def cmd_validate_config(args: argparse.Namespace) -> int:
    errors = validate_config_dict(load_json(args.config))
    print(json.dumps({"valid": not errors, "errors": errors, "config": os.path.abspath(args.config)}, indent=2))
    return 0 if not errors else 1


def cmd_init(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state, now = build_initial_state(args, state_path)
    save_json(state_path, state)
    ensure_auto_refine_gitignore(state_path)
    write_active_session_pointer(state_path, now.isoformat())
    sdir = os.path.dirname(os.path.abspath(state_path))
    print(json.dumps(evaluate_state(state, args.now, for_wave=True, session_dir=sdir), indent=2))
    return 0


def cmd_bootstrap_session(args: argparse.Namespace) -> int:
    print(json.dumps(bootstrap_session_state(args), indent=2))
    return 0


def cmd_finalize_session(args: argparse.Namespace) -> int:
    try:
        summary = finalize_session(
            _resolve_state_path(args),
            now=args.now,
            serve=not args.no_serve,
            host=args.host,
            port=args.port,
        )
    except InvalidMapError as exc:
        print(json.dumps(exc.validation, indent=2), file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0


def cmd_start_round(args: argparse.Namespace) -> int:
    print(json.dumps(start_round_state(_resolve_state_path(args), args), indent=2))
    return 0


def cmd_record_round(args: argparse.Namespace) -> int:
    rc, payload = record_round_state(_resolve_state_path(args), args)
    print(json.dumps(payload, indent=2), file=sys.stderr if rc != 0 else sys.stdout)
    return rc


def cmd_record_wave(args: argparse.Namespace) -> int:
    print(json.dumps(record_wave_state(_resolve_state_path(args), args), indent=2))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    result = evaluate_state(load_json(state_path), args.now, for_wave=args.for_wave, session_dir=os.path.dirname(os.path.abspath(state_path)))
    print(json.dumps(result, indent=2))
    return 0 if result["action"] == "continue" else WRAP_UP_EXIT_CODE


def cmd_status(args: argparse.Namespace) -> int:
    state_path = _resolve_state_path(args)
    state = load_json(state_path)
    resolved_cfg = resolve_config_path_for_status(state_path, state.get("config_path"))
    cfg = load_json(resolved_cfg) if (resolved_cfg and os.path.exists(resolved_cfg)) else None
    summary = {
        "evaluation": evaluate_state(state, args.now, for_wave=True, session_dir=os.path.dirname(os.path.abspath(state_path))),
        "config_path": state.get("config_path"),
        "config": cfg,
        "waves": state.get("waves", []),
        "rounds": state.get("rounds", []),
    }
    print(json.dumps(summary, indent=2))
    return 0


def cmd_extend(args: argparse.Namespace) -> int:
    print(json.dumps(extend_session_state(_resolve_state_path(args), args), indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Project config, stop-condition, and checkpoint controller for auto-refine.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cfg = sub.add_parser("init-config", help="Create and validate .auto-refine/config.json.")
    p_cfg.add_argument("--config", required=True)
    p_cfg.add_argument("--app-name", required=True)
    p_cfg.add_argument("--platform", required=True)
    p_cfg.add_argument("--target-devices", default="")
    p_cfg.add_argument("--hig-standard", default="")
    p_cfg.add_argument("--principle", action="append", default=[])
    p_cfg.add_argument("--auditor-model", default=None)
    p_cfg.add_argument("--auditor-reasoning-effort", default=None)
    p_cfg.add_argument("--record-command", default=None)
    p_cfg.add_argument("--ui-test-command", required=True)
    p_cfg.add_argument("--full-test-command", required=True)
    p_cfg.add_argument("--static-check-command", default=None)
    p_cfg.add_argument("--deploy-command", default=None)
    p_cfg.add_argument("--ledger-path", default=None)
    p_cfg.add_argument("--ledger-target", default=None)
    p_cfg.set_defaults(func=cmd_init_config)

    p_val = sub.add_parser("validate-config", help="Validate an existing .auto-refine/config.json.")
    p_val.add_argument("--config", required=True)
    p_val.set_defaults(func=cmd_validate_config)

    p_init = sub.add_parser("init", help="Initialize run controller state.")
    p_init.add_argument("--state", "--state-file", dest="state", default=None)
    p_init.add_argument("--session-dir", default=None)
    p_init.add_argument("--config", default=None)
    p_init.add_argument("--mode", required=True, choices=["rounds", "until", "hybrid"])
    p_init.add_argument("--rounds", type=int, default=None)
    p_init.add_argument("--until", default=None)
    p_init.add_argument("--tz", default="UTC")
    p_init.add_argument("--buffer-minutes", type=int, default=20)
    p_init.add_argument("--wave-size", type=int, default=5)
    p_init.add_argument("--default-round-sec", type=float, default=180.0)
    p_init.add_argument("--now", default=None)
    p_init.set_defaults(func=cmd_init)

    p_start = sub.add_parser("start-round", help="Record start timestamp for an in-progress round.")
    p_start.add_argument("--state", "--state-file", dest="state", default=None)
    p_start.add_argument("--session-dir", default=None)
    p_start.add_argument("--round-id", required=True)
    p_start.add_argument("--wave", type=int, default=None)
    p_start.add_argument("--path-id", default=None)
    p_start.add_argument("--run-dir", default=None)
    p_start.add_argument("--now", default=None)
    p_start.set_defaults(func=cmd_start_round)

    p_rec = sub.add_parser("record-round", help="Record a completed round result and duration.")
    p_rec.add_argument("--state", "--state-file", dest="state", default=None)
    p_rec.add_argument("--session-dir", default=None)
    p_rec.add_argument("--round-id", required=True)
    p_rec.add_argument("--wave", type=int, default=None)
    p_rec.add_argument("--path-id", default=None)
    p_rec.add_argument("--run-dir", default=None)
    p_rec.add_argument("--defect-ids", default="")
    p_rec.add_argument("--status", required=True, choices=["pass", "fail", "deferred"])
    p_rec.add_argument("--duration-sec", type=float, default=None)
    p_rec.add_argument("--audited-frames", default="")
    p_rec.add_argument("--validate-audited-frames", action="store_true")
    p_rec.add_argument("--notes", default="")
    p_rec.add_argument("--now", default=None)
    p_rec.set_defaults(func=cmd_record_round)

    p_wave = sub.add_parser("record-wave", help="Record a banked wave commit checkpoint.")
    p_wave.add_argument("--state", "--state-file", dest="state", default=None)
    p_wave.add_argument("--session-dir", default=None)
    p_wave.add_argument("--wave", type=int, required=True)
    p_wave.add_argument("--commit", required=True)
    p_wave.add_argument("--rounds", default="")
    p_wave.add_argument("--notes", default="")
    p_wave.add_argument("--now", default=None)
    p_wave.set_defaults(func=cmd_record_wave)

    p_chk = sub.add_parser("check", help="Check whether to continue or wrap up (exit 0 or 10).")
    p_chk.add_argument("--state", "--state-file", dest="state", default=None)
    p_chk.add_argument("--session-dir", default=None)
    p_chk.add_argument("--for-wave", action="store_true")
    p_chk.add_argument("--now", default=None)
    p_chk.set_defaults(func=cmd_check)

    p_st = sub.add_parser("status", help="Print full controller state and pacing summary.")
    p_st.add_argument("--state", "--state-file", dest="state", default=None)
    p_st.add_argument("--session-dir", default=None)
    p_st.add_argument("--now", default=None)
    p_st.set_defaults(func=cmd_status)

    p_boot = sub.add_parser("bootstrap-session", help="Validate config, allocate run-1/, and initialize state.json.")
    p_boot.add_argument("--config", default=".auto-refine/config.json")
    p_boot.add_argument("--allow-pending-config", action="store_true")
    p_boot.add_argument("--runs-root", default=".auto-refine/runs")
    p_boot.add_argument("--task", required=True)
    p_boot.add_argument("--product", default="")
    p_boot.add_argument("--platform", default="")
    p_boot.add_argument("--device", default="")
    p_boot.add_argument("--mode", required=True, choices=["rounds", "until", "hybrid"])
    p_boot.add_argument("--rounds", type=int, default=None)
    p_boot.add_argument("--until", default=None)
    p_boot.add_argument("--tz", default="UTC")
    p_boot.add_argument("--buffer-minutes", type=int, default=20)
    p_boot.add_argument("--wave-size", type=int, default=5)
    p_boot.add_argument("--default-round-sec", type=float, default=180.0)
    p_boot.add_argument("--root-screen", default=None)
    p_boot.add_argument("--root-title", default=None)
    p_boot.add_argument("--discovery-source", action="append", default=[])
    p_boot.add_argument("--source-path", default=None)
    p_boot.add_argument("--source-kind", default=None)
    p_boot.add_argument("--source-platform", default=None)
    p_boot.add_argument("--source-label", default=None)
    p_boot.add_argument("--instruction", action="append", default=[])
    p_boot.add_argument("--target-version", default=None)
    p_boot.add_argument("--ui-technology", default=None)
    p_boot.add_argument("--previous-session-dir", default=None)
    p_boot.add_argument("--now", default=None)
    p_boot.set_defaults(func=cmd_bootstrap_session)

    p_ext = sub.add_parser("extend", help="Extend an active session's deadline or target rounds.")
    p_ext.add_argument("--state", "--state-file", dest="state", default=None)
    p_ext.add_argument("--session-dir", default=None)
    p_ext.add_argument("--until", default=None)
    p_ext.add_argument("--hours", type=float, default=None)
    p_ext.add_argument("--add-rounds", type=int, default=None)
    p_ext.add_argument("--mode", choices=["rounds", "until", "hybrid"], default=None)
    p_ext.add_argument("--buffer-minutes", type=int, default=None)
    p_ext.add_argument("--now", default=None)
    p_ext.set_defaults(func=cmd_extend)

    p_fin = sub.add_parser("finalize-session", help="Validate exploration_map.json, build report, and ensure server.")
    p_fin.add_argument("--state", "--state-file", dest="state", default=None)
    p_fin.add_argument("--session-dir", default=None)
    p_fin.add_argument("--no-serve", action="store_true")
    p_fin.add_argument("--host", default="0.0.0.0")
    p_fin.add_argument("--port", type=int, default=None)
    p_fin.add_argument("--now", default=None)
    p_fin.set_defaults(func=cmd_finalize_session)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        return args.func(args)
    except SessionIntegrityError as exc:
        print(json.dumps({"valid": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 2
    except (ValueError, FileNotFoundError, KeyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
