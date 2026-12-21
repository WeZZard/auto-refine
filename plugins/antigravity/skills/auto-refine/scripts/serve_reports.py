#!/usr/bin/env python3
"""Entrypoint for the per-project HTTP streaming dev server for auto-refine reports."""

from _autorefine.cli.serve_reports import main

if __name__ == "__main__":
    raise SystemExit(main())
