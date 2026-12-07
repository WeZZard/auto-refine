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
10. AC-15: `exploration_map.py` and `build_report.py` enforce the unconditional single-root schema, lifecycle commands, and path-scoped defect validation.
11. AC-16: `build_report.py` lays out a root-anchored single-component graph with solid-supersedes-dashed bridging, distinct edge/root visuals, fullscreen-only legend, `focus_screen` headers, and multi-path node click cycling.
12. AC-17: `serve_reports.py` tolerates legacy `exploration_map.json` runs without `root_screen` and computes accurate fallback screen and defect counts.
13. AC-18: `exploration_map.py` and `build_report.py` enforce Change-First `What Changed` bullets, copy hygiene guardrails, collapsible `Implementation Details`, and semantic-only bottom callout chips.
14. AC-19: Mobile Exploration Map provides native map/photo gestures (in-map inspector sheet, double-tap node focus/reset, canvas zoom/reset, one-thumb drag zoom, inertial pan) styled in the report page's quiet stone/zinc visual system.
15. AC-20: Mobile Exploration Map isolates browser visual-viewport zoom on double-tap and touch interactions so only `#map-stage-transform` scales while `.map-toolbar`, `.mobile-dock`, and `visualViewport.scale` remain locked at `1.0`.
16. AC-21: Exploration Map resolves single-tap vs. double-tap conflicts via a `240ms` `require(toFail:)` deferred single-tap state machine with zero Tap-1 side effects on double-tap or one-thumb drag zoom while preserving `0ms` button latency.
17. AC-24: Report DevServer homepage (`RG-6`) presents historical AutoRefine `Sessions` with accurate round/refined counts, compatible `/runs/` and `/sessions/` routes, `← All Sessions` report back-navigation, and `ArrowUp`/`ArrowDown` + `Enter` selection.
18. AC-25: `exploration_map.py`, `refine_controller.py`, and `build_report.py` record and retroactively reconstruct per-round provenance over a single shared Exploration Map, isolate per-round refinements under `By Round` (`Refined` default + `All` toggle), and navigate rounds, paths, and issues via `ArrowUp` and `ArrowDown` keys.

## VM Maintainer

1. AC-7: Single-host VM readiness never carries over across migration to cluster scope.
2. AC-8: Cluster sync auditing identifies lagging/missing/unreachable nodes, emits staleness alerts, and filters lease hosts.
3. AC-9: Single-pass coded frame pool extraction, `frame_map.json["frames"]`, and `--preserve-window-dirs` archive layout.
4. AC-10: Controller `start-round`, `--state-file`, `active_session.json` resolution, frame validation, and `.auto-refine/config.json` auto-discovery.
5. AC-14: Release secret bundling and isolated-keychain signing identity / Team ID auto-extraction (`tools/setup_release_secrets.py`).
6. AC-22: Exception-safe Core Animation `presentationLayer`, time-conversion, and layer-property inspection across iOS and macOS continuity probes (`AR-12`).
7. AC-23: Lossless `SKILL.md` simplification, `24,000`-byte strict build budget, cross-platform strict validation, and `refine_controller.py` `bootstrap-session` / `finalize-session` helpers (`US-39`, `AR-13`).
8. AC-26: Machine-local test-time queue and per-target merge queues run one work item at a time in submission order, report hardware `host_id`, recover from dead runners and timeouts, run nested items inline, and keep merge targets isolated (`US-42`, `AR-14`).
9. AC-27: Capability- and exclusive-isolation-gated external offload, iOS/iPadOS read-only doctor preflight, symlink-safe workspace packaging, and zero-`ffmpeg` `prepare_audit_jobs.py --rebase-only` host path relocation work end-to-end with local-queue fallback (`US-43`, `AR-16`).
