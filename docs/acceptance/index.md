# Index of Acceptance Criteria

## Table of Contents

Report Reviewer
VM Maintainer

## Report Reviewer

1. AC-1: Entrance Overview replaces Whole-Path Overview and omits comparison controls when unchanged.
2. AC-2: Desktop docks Exploration Steps in the rightmost column on wide screens and auto-collapses when narrow or crowded.
3. AC-3: All Issues mode populates Exploration Steps with the parent path and highlights `defect.step_index`.
4. AC-4: Mobile topbar places the Exploration Steps trigger rightmost next to Session Overview and theme toggle.
5. AC-5: Recording captures `device_display` specs and fallback inference supplies dimensions for historical sessions.
6. AC-6: Desktop media respects both physical size upper bounds and remaining stage space across phone and tablet profiles.
7. AC-11: Desktop Wipe Slider center handle receives `ew-resize` pointer input cleanly without triggering native image drag or opening the Lightbox.
8. AC-12: Lightbox renders frosted translucent chrome, supports Before/After switching, and animates cleanly from/to clicked source media.
9. AC-13: Mobile `Exploration Steps` drawer locks underlying page scroll on open and restores prior scroll offset on close.

## VM Maintainer

1. AC-7: Single-host VM readiness never carries over across migration to cluster scope.
2. AC-8: Cluster sync auditing identifies lagging/missing/unreachable nodes, emits staleness alerts, and filters lease hosts.
3. AC-9: Single-pass coded frame pool extraction, `frame_map.json["frames"]`, and `--preserve-window-dirs` archive layout.
4. AC-10: Controller `start-round`, `--state-file`, `active_session.json` resolution, frame validation, and `.auto-refine/config.json` auto-discovery.
5. AC-14: Release secret bundling and isolated-keychain signing identity / Team ID auto-extraction (`tools/setup_release_secrets.py`).
