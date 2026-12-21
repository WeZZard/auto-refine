#!/usr/bin/env python3
"""Entrypoint for building the macOS continuity probe dylib and `AutoRefineMacRecorder.app` bundle."""

from _autorefine.cli.build_macos_probe import main

if __name__ == "__main__":
    raise SystemExit(main())
