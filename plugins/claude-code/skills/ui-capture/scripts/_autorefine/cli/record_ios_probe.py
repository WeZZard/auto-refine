"""Command-line interface for synchronized iOS screen capture, probe injection, and session/run layout."""

from __future__ import annotations

import argparse
import json
import os

from _autorefine.capture.ios_doctor import run_ios_doctor
from _autorefine.capture.ios_recorder import record_ios_case
from _autorefine.capture.queue_runner import ensure_queued
from _autorefine.capture.run_layout import init_session_and_run, load_project_config_defaults


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manage isolated auto-refine session/run directories and synchronized iOS capture."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser(
        "doctor",
        help="Read-only diagnostic check for iOS/iPadOS Simulator capture readiness (never queues or boots).",
    )
    p_doc.add_argument("--platform", default="ios", choices=["ios", "ipados"], help="Target Simulator platform.")
    p_doc.add_argument("--device", default="", help="Optional Simulator device name substring or UDID.")
    p_doc.add_argument(
        "--require-booted",
        action="store_true",
        default=False,
        help="Require at least one matching Simulator device to already be in the Booted state.",
    )

    p_init = sub.add_parser("init-session", help="Initialize or advance a session directory to run-N.")
    p_init.add_argument("--runs-root", default=os.path.join(".auto-refine", "runs"))
    p_init.add_argument("--session-dir", default=None, help="Existing session dir to allocate next run-N in.")
    p_init.add_argument("--project-config", default=None, help="Optional path to .auto-refine/config.json.")
    p_init.add_argument("--task", required=True, help="Task name slug source (e.g. sheet-polish).")
    p_init.add_argument("--product", default=None, help="Product or target name (defaults from .auto-refine/config.json).")
    p_init.add_argument("--platform", default=None, help="Target platform (defaults from .auto-refine/config.json).")
    p_init.add_argument("--tz", default="UTC", help="Timezone for session ID timestamp (default: UTC).")
    p_init.add_argument("--device", default="", help="Optional device name or UDID metadata.")

    p_rec = sub.add_parser("record-case", help="Record one iOS Simulator test case into run-N/cases/<case_id>/ .")
    p_rec.add_argument("--run-dir", required=True, help="Target run-N directory path.")
    p_rec.add_argument("--case-id", required=True, help="Test case identifier.")
    p_rec.add_argument("--udid", default="booted", help="Booted Simulator UDID (default: booted).")
    p_rec.add_argument("--probe-dylib", default=None, help="Optional path to AutoRefineContinuityProbe.dylib.")
    p_rec.add_argument("--auto-build-probe", action="store_true", help="Compile/cache the probe dylib automatically.")
    p_rec.add_argument(
        "--probe-mode",
        default="auto",
        choices=["auto", "xcuitest", "direct", "off"],
        help="Probe injection mode: xcuitest exports TEST_RUNNER_AUTO_REFINE_*, direct exports SIMCTL_CHILD_* (default: auto).",
    )
    p_rec.add_argument("--settle-after", type=float, default=0.25, help="Seconds to wait after test exit before SIGINT.")
    p_rec.add_argument(
        "--startup-timeout",
        type=float,
        default=15.0,
        help="Seconds to wait for simctl Recording started handshake.",
    )
    p_rec.add_argument("command", nargs=argparse.REMAINDER, help="Target test command prefixed with `--`.")

    args = parser.parse_args()
    if args.cmd == "doctor":
        code, report = run_ios_doctor(
            platform=args.platform,
            device=args.device,
            require_booted=args.require_booted,
        )
        print(json.dumps(report, indent=2))
        return code

    if args.cmd == "init-session":
        proj_cfg = load_project_config_defaults(args.project_config)
        product = args.product or proj_cfg.get("app_name")
        platform = args.platform or proj_cfg.get("platform")
        device = args.device
        if not device:
            td = proj_cfg.get("target_devices")
            if isinstance(td, list) and td:
                device = str(td[0])
        if not product or not platform:
            parser.error("init-session requires --product and --platform (or .auto-refine/config.json defaults).")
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

    if args.cmd == "record-case":
        cmd = list(args.command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            parser.error("record-case requires a test command after `--`.")
        ensure_queued(label=f"record_ios_probe record-case {args.case_id}")
        res = record_ios_case(
            run_dir=args.run_dir,
            case_id=args.case_id,
            udid=args.udid,
            command=cmd,
            probe_dylib=args.probe_dylib,
            auto_build_probe=args.auto_build_probe,
            settle_after_sec=args.settle_after,
            probe_mode=args.probe_mode,
            startup_timeout_sec=args.startup_timeout,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["case"]["exit_code"] == 0 else 1

    return 1
