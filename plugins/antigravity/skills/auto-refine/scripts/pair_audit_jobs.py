#!/usr/bin/env python3
"""Entrypoint for isolated blind observation + two-judge paired comparison job preparation and reconciliation."""

from _autorefine.cli.pair_audit_jobs import main

if __name__ == "__main__":
    raise SystemExit(main())
