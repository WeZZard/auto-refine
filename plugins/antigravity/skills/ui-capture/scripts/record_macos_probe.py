#!/usr/bin/env python3
"""Entrypoint for synchronized macOS screen capture, doctor diagnostics, and VM cluster management."""

from _autorefine.cli.record_macos_probe import main

if __name__ == "__main__":
    raise SystemExit(main())
