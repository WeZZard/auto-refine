"""Command-line interface for the per-project HTTP streaming dev server for auto-refine reports."""

from __future__ import annotations

import argparse
import json

from _autorefine.report import DEFAULT_HOST, ensure_server, run_server, server_status, stop_server


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Auto-refine per-project streaming report server")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("ensure", "serve", "status", "stop"):
        p = sub.add_parser(name)
        p.add_argument("--runs-root", required=True, help="Directory containing <session_id>/report/ bundles")
        p.add_argument("--state-file", default=None, help="Override path to server.json")
        if name in ("ensure", "serve"):
            p.add_argument("--host", default=DEFAULT_HOST, help="Bind host (default: 0.0.0.0)")
            p.add_argument("--port", type=int, default=None, help="Bind port (default: deterministic per project)")
        if name in ("ensure", "status"):
            p.add_argument("--session", default=None, help="Highlight direct URL for this session ID")
        if name in ("ensure", "status", "stop"):
            p.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.command == "serve":
        return run_server(args.runs_root, host=args.host, port=args.port, state_file=args.state_file)

    if args.command == "ensure":
        info = ensure_server(
            args.runs_root,
            host=args.host,
            port=args.port,
            state_file=args.state_file,
            session_id=args.session,
        )
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            verb = "Reused" if info.get("reused") else "Started"
            print(f"{verb} auto-refine report server (pid={info['pid']}, port={info['port']})")
            if info.get("session_url"):
                print(f"Latest Session: {info['session_url']}")
            print(f"Runs Hub:       {info['hub_url']}")
            print(f"Latest Redirect:{info['latest_url']}")
        return 0

    if args.command == "status":
        info = server_status(args.runs_root, state_file=args.state_file, session_id=args.session)
        if args.json:
            print(json.dumps(info, indent=2))
        elif info["running"]:
            print(f"Running (pid={info['pid']}, port={info['port']}, runs={info['run_count']})")
            print(f"Runs Hub: {info['hub_url']}")
        else:
            print(f"Stopped (runs={info['run_count']})")
        return 0

    if args.command == "stop":
        info = stop_server(args.runs_root, state_file=args.state_file)
        if args.json:
            print(json.dumps(info, indent=2))
        else:
            print("Stopped" if info.get("stopped") else f"Not stopped ({info.get('reason')})")
        return 0

    return 1
