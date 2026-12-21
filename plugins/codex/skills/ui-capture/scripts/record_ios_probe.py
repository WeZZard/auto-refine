#!/usr/bin/env python3
"""Entrypoint for synchronized iOS screen capture, probe injection, and session/run layout."""

from _autorefine.cli.record_ios_probe import main

if __name__ == "__main__":
    raise SystemExit(main())
