#!/usr/bin/env python3
"""Unified CLI entrypoint for auto-refine (`autorefine.py <group> <subcommand> ...`)."""

from __future__ import annotations

import json
import os
import stat
import sys
from typing import Any

_GROUP_SPECS: tuple[tuple[str, str, str], ...] = (
    ("session", "session", "Manage config, brief, source lock, guidelines, baselines, pacing, and finalization"),
    ("defects", "ledgers", "Manage standalone tracked defects in <session_dir>/defects.json"),
    ("exploration-map", "exploration_map", "Manage single-root exploration state graphs and edge behaviors in exploration_map.json"),
    ("capture", "capture", "Build probes, record iOS, iPadOS and macOS apps, pack/unpack workspace, slice frames, verify integrity"),
    ("audit", "audit", "Prepare blind reviews and reconcile quality checks and source comparisons"),
    ("report", "report", "Build versioned offline comparison reports and manage the HTTP Range report hub"),
    ("work-queue", "work_queue", "Manage machine-local FIFO test and per-target merge queues"),
)
_GROUP_TO_MODULE: dict[str, str] = {group: module for group, module, _ in _GROUP_SPECS}


def _installed_modules() -> set[str]:
    pkg_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_autorefine")
    if not os.path.isdir(pkg_dir):
        return set()
    on_disk = {
        os.path.splitext(fn)[0]
        for fn in os.listdir(pkg_dir)
        if fn.endswith(".py") and fn != "__init__.py" and os.path.isfile(os.path.join(pkg_dir, fn))
    }
    runtime_path = os.path.join(pkg_dir, "adapter_runtime.json")
    try:
        st = os.stat(runtime_path)
    except FileNotFoundError:
        return on_disk
    except OSError as exc:
        raise ValueError(f"Cannot inspect adapter_runtime.json at {runtime_path}: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Malformed adapter_runtime.json at {runtime_path}: expected a regular file.")
    try:
        with open(runtime_path, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Malformed adapter_runtime.json at {runtime_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Malformed adapter_runtime.json at {runtime_path}: top-level JSON must be an object.")
    declared = payload.get("modules")
    if not isinstance(declared, list) or not all(isinstance(m, str) for m in declared):
        raise ValueError(
            f"Malformed adapter_runtime.json at {runtime_path}: 'modules' must be a list of module names."
        )
    return on_disk & set(declared)


def _format_usage(installed: set[str]) -> str:
    lines = ["usage: autorefine.py <group> <subcommand> [options]", "", "Command groups:"]
    has_report = "report" in installed
    for group, module, desc in _GROUP_SPECS:
        if module not in installed:
            continue
        effective_desc = (
            "Manage config, brief, source lock, guidelines, baselines, and pacing"
            if group == "session" and not has_report
            else desc
        )
        lines.append(f"  {group:<16} {effective_desc}")
    lines.extend((
        "",
        "Use python3 autorefine.py <group> --help to list commands in this skill.",
        "Append --help to any command for its inputs, outputs and an example.",
        "For example, run python3 autorefine.py capture ios record-case --help.",
    ))
    return "\n".join(lines)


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
    except (RuntimeError, ValueError, FileNotFoundError) as exc:
        print(f"Error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        installed = _installed_modules()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    usage = _format_usage(installed)
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0] in ("-h", "--help"):
        print(usage)
        return 0

    group, rest = raw[0], raw[1:]
    required_module = _GROUP_TO_MODULE.get(group)
    if required_module is None:
        print(f"Error: unknown command group '{group}'.\n\n{usage}", file=sys.stderr)
        return 2
    if required_module not in installed:
        print(f"Error: command group '{group}' is not available in this skill slice.\n\n{usage}", file=sys.stderr)
        return 2

    if group == "session":
        from _autorefine.session import cli_main
        return cli_main(rest, finalize_handler=_cmd_session_finalize if "report" in installed else None)
    if group == "defects":
        from _autorefine.ledgers import defects_cli_main
        from _autorefine.session import sync_session
        return defects_cli_main(rest, after_write=sync_session)
    if group == "exploration-map":
        from _autorefine.exploration_map import cli_main
        from _autorefine.session import sync_session
        return cli_main(rest, after_write=sync_session)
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

    print(f"Error: unknown command group '{group}'.\n\n{usage}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
