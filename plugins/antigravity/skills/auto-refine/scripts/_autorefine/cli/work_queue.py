"""Command-line interface for auto-refine one-slot FIFO work queues (`test` and `merge-<hash>`)."""

from __future__ import annotations

import argparse
import json
import os
import sys

from _autorefine.capture.queue_runner import (
    cancel,
    note_stderr,
    prune_queues,
    run,
    run_item,
    status,
    submit,
    wait,
)
from _autorefine.capture.queue_store import (
    EXIT_USAGE,
    QueueError,
    TEST_QUEUE,
    host_machine_id,
    merge_queue_name,
    queue_dir,
    write_json_atomic,
)


def _resolve_queue(args: argparse.Namespace) -> str:
    target = getattr(args, "merge_target", None)
    if not target:
        return TEST_QUEUE
    repo, branch = target
    name = merge_queue_name(repo, branch)
    meta_path = queue_dir(name) / "meta.json"
    if not meta_path.exists():
        queue_dir(name).mkdir(parents=True, exist_ok=True)
        write_json_atomic(meta_path, {"kind": "merge", "repo": os.path.realpath(repo), "branch": branch})
    return name


def _split_command(argv: list[str]) -> tuple[list[str], list[str]]:
    if "--" in argv:
        i = argv.index("--")
        return argv[:i], argv[i + 1 :]
    return argv, []


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_runner"]:
        return run_item(argv[1], int(argv[2]))
    own, command = _split_command(argv)

    parser = argparse.ArgumentParser(description="auto-refine one-slot FIFO work queues (test and per-target merge).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_target(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--merge-target",
            nargs=2,
            metavar=("REPO", "BRANCH"),
            help="Use the merge queue of this repository and branch instead of the test queue.",
        )

    for cmd_name in ("submit", "run"):
        p = sub.add_parser(cmd_name)
        add_target(p)
        p.add_argument("--cwd", default=None)
        p.add_argument(
            "--timeout",
            type=float,
            default=None,
            help="Time limit for the command in seconds (0 disables). Default: 3600 test, 1800 merge.",
        )
        p.add_argument("--label", default=None)
    p = sub.add_parser("wait")
    p.add_argument("id")
    p.add_argument("--timeout", type=float, default=None, help="Stop waiting after this many seconds (exit 75).")
    p.add_argument("--no-log", action="store_true", help="Do not stream the item's output.")
    p = sub.add_parser("status")
    p.add_argument("id", nargs="?")
    add_target(p)
    p.add_argument("--all", action="store_true", help="Show every queue under the queue root.")
    p = sub.add_parser("prune", help="Reap dead runners and delete expired terminal items.")
    add_target(p)
    p.add_argument("--all", action="store_true", help="Prune every queue under the queue root.")
    p = sub.add_parser("cancel")
    p.add_argument("id")
    sub.add_parser("host-id", help="Print the canonical hardware host identifier as JSON without touching queues.")

    args = parser.parse_args(own)
    try:
        if args.cmd == "host-id":
            print(json.dumps({"host_id": host_machine_id(), "platform": sys.platform}, indent=2))
            return 0
        if args.cmd == "submit":
            print(json.dumps(submit(_resolve_queue(args), command, args.cwd, args.timeout, args.label), indent=2))
            return 0
        if args.cmd == "run":
            return run(_resolve_queue(args), command, args.cwd, args.timeout, args.label)
        if args.cmd == "wait":
            return wait(args.id, args.timeout, stream_log=not args.no_log)
        if args.cmd == "status":
            name = None if args.id else _resolve_queue(args)
            print(json.dumps(status(name, args.id, args.all), indent=2))
            return 0
        if args.cmd == "prune":
            print(json.dumps(prune_queues(_resolve_queue(args), args.all), indent=2))
            return 0
        if args.cmd == "cancel":
            print(json.dumps(cancel(args.id), indent=2))
            return 0
    except QueueError as exc:
        note_stderr(str(exc))
        return EXIT_USAGE
    return EXIT_USAGE
