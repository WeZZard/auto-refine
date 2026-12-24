#!/usr/bin/env python3
"""Unified CLI entrypoint for auto-refine (`autorefine.py <group> <subcommand> ...`)."""

from __future__ import annotations

import json
import sys
from typing import Any

_USAGE = """usage: autorefine.py <group> <subcommand> [options]

Command groups:
  session          Manage config, brief, source lock, guidelines, baselines, pacing, and finalization
  behaviors        Manage observed BDD behaviors in <session_dir>/behaviors.json
  defects          Manage standalone tracked defects in <session_dir>/defects.json
  exploration-map  Manage single-root exploration state graphs in exploration_map.json
  capture          Build probes, run iOS/macOS capture, pack/unpack workspace, slice frames, verify integrity
  audit            Prepare blind observer/judge jobs and reconcile paired verdicts
  report           Build versioned offline comparison reports and manage the HTTP Range report hub
  work-queue       Manage machine-local FIFO test and per-target merge queues
"""


def _cmd_session_finalize(args: Any) -> int:
    from _autorefine.report import InvalidMapError, finalize_session
    from _autorefine.session import _resolve_state_path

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


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] in ("-h", "--help"):
        print(_USAGE.rstrip())
        return 0

    group, rest = raw[0], raw[1:]
    if group == "session":
        from _autorefine.session import cli_main
        return cli_main(rest, finalize_handler=_cmd_session_finalize)
    if group == "behaviors":
        from _autorefine.ledgers import behaviors_cli_main
        return behaviors_cli_main(rest)
    if group == "defects":
        from _autorefine.ledgers import defects_cli_main
        return defects_cli_main(rest)
    if group == "exploration-map":
        from _autorefine.exploration_map import cli_main
        return cli_main(rest)
    if group == "capture":
        from _autorefine.capture import cli_main
        return cli_main(rest)
    if group == "audit":
        from _autorefine.audit import cli_main
        return cli_main(rest)
    if group == "report":
        from _autorefine.report import cli_main
        return cli_main(rest)
    if group == "work-queue":
        from _autorefine.work_queue import cli_main
        return cli_main(rest)

    print(f"Error: unknown command group '{group}'.\n\n{_USAGE.rstrip()}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
