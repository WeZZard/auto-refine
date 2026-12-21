#!/usr/bin/env python3
"""Entrypoint for compiling and caching the iOS continuity probe dylib."""

from _autorefine.cli.build_ios_probe import main

if __name__ == "__main__":
    raise SystemExit(main())
