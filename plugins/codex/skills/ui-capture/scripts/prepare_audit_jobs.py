#!/usr/bin/env python3
"""Entrypoint for deterministic on-disk single-app frame slicing and audit job packing."""

from _autorefine.cli.prepare_audit_jobs import main

if __name__ == "__main__":
    raise SystemExit(main())
