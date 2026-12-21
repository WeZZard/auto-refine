"""Command-line interface for synchronized macOS screen capture, doctor diagnostics, and VM cluster management."""

from __future__ import annotations

import argparse
import json
import os
import sys

from _autorefine.capture.macos_cluster import (
    audit_cluster_sync,
    format_cluster_sync_table,
    rank_cluster_images,
)
from _autorefine.capture.macos_doctor import (
    check_probe_compatibility,
    request_screen_capture_permission,
    run_doctor,
)
from _autorefine.capture.macos_env import (
    load_local_env_config,
    resolve_local_env_config_path,
    save_local_env_config,
)
from _autorefine.capture.macos_installer import (
    install_recorder_app,
    uninstall_recorder_app,
)
from _autorefine.capture.macos_recorder import record_macos_case
from _autorefine.capture.macos_signature import (
    EXIT_PERMISSION_OR_CONSENT,
    EXIT_PROBE_COMPAT,
    RECORDER_APP_ENV,
    check_recorder_update,
)
from _autorefine.capture.queue_runner import ensure_queued
from _autorefine.capture.run_layout import init_session_and_run, load_project_config_defaults


def _read_json_arg(input_arg: str) -> object:
    if input_arg == "-":
        return json.loads(sys.stdin.read())
    with open(input_arg, "r", encoding="utf-8") as fh:
        return json.loads(fh.read())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage isolated auto-refine session directories and synchronized macOS capture."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-session", help="Initialize or advance a session directory to run-N.")
    p_init.add_argument("--runs-root", default=os.path.join(".auto-refine", "runs"))
    p_init.add_argument("--session-dir", default=None, help="Existing session dir to allocate next run-N in.")
    p_init.add_argument("--project-config", default=None, help="Optional path to .auto-refine/config.json.")
    p_init.add_argument("--task", required=True, help="Task name slug source.")
    p_init.add_argument("--product", default=None, help="Product or target name (defaults from .auto-refine/config.json).")
    p_init.add_argument("--platform", default=None, help="Target platform (defaults from .auto-refine/config.json).")
    p_init.add_argument("--tz", default="UTC", help="Timezone for session ID timestamp (default: UTC).")
    p_init.add_argument("--device", default="", help="Optional host/VM device label.")

    p_rec = sub.add_parser("record-case", help="Record one macOS UI case into run-N/cases/<case_id>/.")
    p_rec.add_argument("--run-dir", required=True, help="Target run-N directory path.")
    p_rec.add_argument("--case-id", required=True, help="Test case identifier.")
    p_rec.add_argument("--probe-dylib", default=None, help="Optional path to AutoRefineMacContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile/cache the macOS probe dylib.")
    p_rec.add_argument(
        "--probe-mode",
        default="direct",
        choices=["direct", "harness", "off"],
        help="direct exports DYLD_INSERT_LIBRARIES to command; harness sets AUTO_REFINE_PROBE_DYLIB/LOG only.",
    )
    p_rec.add_argument("--settle-after", type=float, default=0.25, help="Seconds to wait after exit before stop.")
    p_rec.add_argument("--lead-in", type=float, default=0.20, help="Seconds to wait after recording start.")
    p_rec.add_argument(
        "--startup-timeout-sec",
        type=float,
        default=15.0,
        help="Seconds to wait for AutoRefineMacRecorder.app Frame-0 startup handshake (default: 15.0).",
    )
    p_rec.add_argument(
        "--recorder-app",
        default=None,
        help=f"Optional override path to signed AutoRefineMacRecorder.app (env: {RECORDER_APP_ENV}).",
    )
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Target command prefixed with `--`.")

    p_doc = sub.add_parser("doctor", help="Run strict read-only macOS recorder & session readiness check.")
    p_doc.add_argument("--recorder-app", default=None, help="Optional override path to AutoRefineMacRecorder.app.")
    p_doc.add_argument(
        "--require-release-signature",
        action="store_true",
        help="Require notarization + Gatekeeper spctl pass in addition to valid non-cdhash signature.",
    )
    p_doc.add_argument(
        "--smoke-timeout-sec",
        type=float,
        default=2.5,
        help="Seconds to wait for non-blocking 1-frame capture verification (default: 2.5).",
    )
    p_doc.add_argument("--check-update", action="store_true", help="Include non-blocking latest-release check.")
    p_doc.add_argument("--check-probe-compat", action="store_true", help="Check clang, SIP, and Hardened Runtime.")
    p_doc.add_argument("--target-app", default=None, help="Optional target .app path for --check-probe-compat.")

    p_inst = sub.add_parser("install-recorder", help="Download or import signed AutoRefineMacRecorder.app.")
    p_inst.add_argument("--app-path", default=None)
    p_inst.add_argument("--from-archive", default=None)
    p_inst.add_argument("--from-app", default=None)
    p_inst.add_argument("--release-url", default=None)
    p_inst.add_argument("--sha256", default=None)
    p_inst.add_argument("--sha256-url", default=None)
    p_inst.add_argument("--allow-dev-signed", action="store_true")
    p_inst.add_argument("--remove-legacy-applications", action="store_true")

    p_uninst = sub.add_parser("uninstall-recorder", help="Stop and remove AutoRefineMacRecorder bundle and cache.")
    p_uninst.add_argument("--app-path", default=None)
    p_uninst.add_argument("--config", default=None)
    p_uninst.add_argument("--cache-dir", default=None)
    p_uninst.add_argument("--purge-config", action="store_true")
    p_uninst.add_argument("--dry-run", action="store_true")

    p_upd = sub.add_parser("check-update", help="Non-blocking check for newer AutoRefineMacRecorder releases.")
    p_upd.add_argument("--recorder-app", default=None)
    p_upd.add_argument("--timeout-sec", type=float, default=3.0)

    p_compat = sub.add_parser("check-probe-compat", help="Check clang, SIP, and Hardened Runtime compatibility.")
    p_compat.add_argument("--target-app", default=None)

    p_rank = sub.add_parser("rank-images", help="Rank cluster VM image candidates.")
    p_rank.add_argument("--input", required=True)
    p_rank.add_argument("--required-os", default=None)

    p_sync = sub.add_parser("audit-cluster-sync", help="Audit multi-node cluster image sync parity.")
    p_sync.add_argument("--input", required=True)
    p_sync.add_argument("--image", default=None)
    p_sync.add_argument("--stale-hours", type=float, default=24.0)
    p_sync.add_argument("--format", choices=["json", "table"], default="json")
    p_sync.add_argument("--now", default=None)
    p_sync.add_argument("--strict", action="store_true")

    p_req = sub.add_parser("request-permission", help="Register AutoRefineMacRecorder.app in Screen Recording.")
    p_req.add_argument("--recorder-app", default=None)
    p_req.add_argument("--no-open-settings", action="store_true")

    p_env = sub.add_parser("env-config", help="Read or write machine-local macOS execution topology.")
    p_env.add_argument("--config", default=None)
    p_env.add_argument("--show", action="store_true")
    p_env.add_argument("--mode", choices=["local", "isolated-vm", "physical-mac"], default=None)
    p_env.add_argument("--provider", default=None)
    p_env.add_argument("--target", default=None)
    p_env.add_argument("--os-version", default=None)
    p_env.add_argument("--doctor-status", default=None)
    p_env_decline = p_env.add_mutually_exclusive_group()
    p_env_decline.add_argument("--decline-vm", action="store_true")
    p_env_decline.add_argument("--clear-vm-decline", action="store_true")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.cmd == "init-session":
        proj_cfg = load_project_config_defaults(args.project_config)
        product = args.product or proj_cfg.get("app_name")
        platform = args.platform or proj_cfg.get("platform") or "macos"
        td = proj_cfg.get("target_devices")
        device = args.device or (str(td[0]) if isinstance(td, list) and td else "pilot-macos27")
        if not product:
            parser.error("init-session requires --product (or app_name in .auto-refine/config.json).")
        manifest = init_session_and_run(
            runs_root=args.runs_root,
            task=args.task,
            product=str(product),
            platform=str(platform),
            tz_name=args.tz,
            session_dir=args.session_dir,
            device=device,
        )
        print(json.dumps(manifest, indent=2))
        return 0
    if args.cmd == "doctor":
        report = run_doctor(
            recorder_app=args.recorder_app,
            require_release_signature=args.require_release_signature,
            smoke_timeout_sec=args.smoke_timeout_sec,
            check_update=args.check_update,
            check_probe_compat=args.check_probe_compat,
            target_app=args.target_app,
        )
        print(json.dumps(report, indent=2))
        return int(report["exit_code"])
    if args.cmd == "install-recorder":
        print(
            json.dumps(
                install_recorder_app(
                    app_path=args.app_path,
                    from_archive=args.from_archive,
                    from_app=args.from_app,
                    release_url=args.release_url,
                    sha256=args.sha256,
                    sha256_url=args.sha256_url,
                    allow_dev_signed=args.allow_dev_signed,
                    remove_legacy_applications=args.remove_legacy_applications,
                ),
                indent=2,
            )
        )
        return 0
    if args.cmd == "uninstall-recorder":
        print(
            json.dumps(
                uninstall_recorder_app(
                    app_path=args.app_path,
                    config_path=args.config,
                    cache_dir=args.cache_dir,
                    purge_config=args.purge_config,
                    dry_run=args.dry_run,
                ),
                indent=2,
            )
        )
        return 0
    if args.cmd == "check-update":
        print(json.dumps(check_recorder_update(app_path=args.recorder_app, timeout_sec=args.timeout_sec), indent=2))
        return 0
    if args.cmd == "check-probe-compat":
        info = check_probe_compatibility(target_app=args.target_app)
        print(json.dumps(info, indent=2))
        return 0 if info["compatible"] else EXIT_PROBE_COMPAT
    if args.cmd == "rank-images":
        ranked = rank_cluster_images(_read_json_arg(args.input), required_os=args.required_os)  # type: ignore[arg-type]
        print(json.dumps({"required_os": args.required_os, "count": len(ranked), "images": ranked}, indent=2))
        return 0
    if args.cmd == "audit-cluster-sync":
        sync_report = audit_cluster_sync(
            _read_json_arg(args.input),  # type: ignore[arg-type]
            image=args.image,
            stale_hours=args.stale_hours,
            now_utc=args.now,
        )
        print(format_cluster_sync_table(sync_report) if args.format == "table" else json.dumps(sync_report, indent=2))
        return 1 if (args.strict and not sync_report["fully_synced"]) else 0
    if args.cmd == "request-permission":
        info = request_screen_capture_permission(recorder_app=args.recorder_app, open_settings=not args.no_open_settings)
        print(json.dumps(info, indent=2))
        return 0 if info["granted"] else EXIT_PERMISSION_OR_CONSENT
    if args.cmd == "env-config":
        if any(
            (
                args.mode is not None,
                args.decline_vm,
                args.clear_vm_decline,
                args.os_version is not None,
                args.provider is not None,
                args.target is not None,
                args.doctor_status is not None,
            )
        ):
            out = save_local_env_config(
                mode=args.mode,
                vm_provider=args.provider,
                vm_target=args.target,
                config_path=args.config,
                os_version=args.os_version,
                decline_vm=args.decline_vm,
                clear_vm_decline=args.clear_vm_decline,
                last_doctor_status=args.doctor_status,
            )
        else:
            out = {
                "config_path": resolve_local_env_config_path(args.config),
                "config": load_local_env_config(args.config),
            }
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "record-case":
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("record-case requires a target command after `--`.")
        ensure_queued(label=f"record_macos_probe record-case {args.case_id}")
        res = record_macos_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            command=cmd,
            probe_dylib=args.probe_dylib,
            auto_build_probe=args.auto_build_probe,
            probe_mode=args.probe_mode,
            settle_after_sec=args.settle_after,
            lead_in_sec=args.lead_in,
            startup_timeout_sec=args.startup_timeout_sec,
            recorder_app=args.recorder_app,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1
    return 1
