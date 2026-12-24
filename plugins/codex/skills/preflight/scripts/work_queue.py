#!/usr/bin/env python3
"""Entrypoint for auto-refine one-slot FIFO work queues (`test` and `merge-<hash>`)."""

from _autorefine.cli.work_queue import main

if __name__ == "__main__":
    raise SystemExit(main())
