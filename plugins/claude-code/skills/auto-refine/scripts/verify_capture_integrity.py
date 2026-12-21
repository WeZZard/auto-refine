#!/usr/bin/env python3
"""Entrypoint for capture freshness (`check-stale`) and input-event (`check-inputs`) verification."""

from _autorefine.cli.verify_capture_integrity import main

if __name__ == "__main__":
    raise SystemExit(main())
