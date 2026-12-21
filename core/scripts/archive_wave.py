#!/usr/bin/env python3
"""Entrypoint for archiving audited PNG frames and pruning raw dumps."""

from _autorefine.cli.archive_wave import main

if __name__ == "__main__":
    raise SystemExit(main())
