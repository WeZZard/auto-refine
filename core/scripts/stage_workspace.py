#!/usr/bin/env python3
"""Entrypoint for symlink-safe workspace archive packing and unpacking."""

from _autorefine.cli.stage_workspace import main

if __name__ == "__main__":
    raise SystemExit(main())
