# Architecture: Offline Comparison Report Pipeline

## AR-1: Device Display Profile Capture and Fallback Resolution

```mermaid
flowchart TD
    R["record_ios_probe.py"] -->|"simctl devicetype capabilities.plist"| M["recording_meta.json (device_display)"]
    M --> B["build_report.py (_resolve_session_display_profile)"]
    U["Legacy UDID lookup"] --> B
    D["Pixel resolution table fallback"] --> B
    B --> J["MODEL.device_display + per-asset frame_size"]
```

- `record_ios_probe.resolve_simulator_display_profile(udid)` queries `xcrun simctl list devices -j`, resolves `deviceTypeIdentifier` from `xcrun simctl list devicetypes -j`, and parses `Contents/Resources/capabilities.plist` (`ScreenDimensionsCapability`: `main-screen-width`, `main-screen-height`, `main-screen-scale`, `main-screen-pitch`).
- It emits `device_display` containing `device_name`, `device_type_id`, `width_px`, `height_px`, `scale`, `ppi`, `physical_width_mm`, `physical_height_mm`, and `form_factor` (`phone`, `tablet`, or `desktop`) into `recording_meta.json` without failing if simulator lookup is unavailable.
- `build_report.py` prefers `recording_meta.json["device_display"]` found across session cases/runs, falls back to live `udid` resolution, and finally infers PPI and physical millimeter bounds from common iOS, iPadOS, and macOS pixel dimensions.
- Every packaged image asset carries `frame_size: [w, h]`, and packaged videos carry `video_size` / `compare_video_size` when available.

## AR-2: Entrance Frame Visual Difference Classifier

- `build_report._frames_visually_differ(before_path, after_path)` returns `False` when only one frame is present or when both files are byte-identical.
- Otherwise it decodes downscaled `120xH` RGB frames via `ffmpeg`, counts grid cells whose channel L1 delta exceeds `36`, ignores top `4%` status-bar-only changes when the lower `96%` of the screen is unchanged, and sets `entrance_changed = True` when changed-cell coverage reaches `>= 0.005` (`0.5%`).
- When `ffmpeg` is unavailable, `_frames_visually_differ` returns `True` only when raw bytes or probed dimensions differ, preserving zero-dependency degradation.

## AR-3: Client-Side Responsive Workbench and Dual-Bound Sizing

- A `ResizeObserver` on `.stage-pane` and `#stage-review-content` paired with `window.resize` re-evaluates `syncResponsiveStepsLayout()` and `applyPhysicalMediaBounds()`.
- Each `.media-frame`, `.wipe-stage`, `.entrance-single-wrap`, and `.video-canvas-wrap` carries `data-media-w` and `data-media-h` attributes so pure DOM math computes exact clamped CSS pixel bounds before `syncAllWipeStages()` updates wipe overlay widths.
- `openZoom(src, annotations, side, caption, scopeKey, opts)` accepts `{ sourceEl, pair }` context, seeds `fitLightboxImage(hintW, hintH)` immediately from decoded DOM image dimensions, toggles `#lightbox-side-switch`, and drives FLIP shared-element open/close transforms alongside `.lightbox.hidden` opacity/visibility transitions (`display: flex !important; opacity: 0; visibility: hidden; pointer-events: none`) so `.hidden` remains synchronous on close.
- `syncOverlayScrollLock()` paired with `wireOverlayScrollContainment()` tracks `window.scrollY` before applying `body.drawer-scroll-lock` on mobile drawer/modal presentation, suppresses background scroll chaining on `#drawer-backdrop` and non-overflowing `#steps-drawer` / `#nav-drawer` panels while allowing internal list scrolling when items overflow, and restores exact `window.scrollY` on close.

## AR-7: Single-Root Schema and Write-Time Guardrails (`exploration_map.py`)

- `init_exploration_map` requires a valid canonical slug `root_screen` (`^[a-z][a-z0-9_-]*$`), records `"root_screen"` at top level, and registers `root_screen` in `screens[]`.
- Every screen identifier (`root_screen`, `screen_id`, `entry_screen`, `focus_screen`, `from_screen`, `to_screen`, `scene_screen`) is validated against `^[a-z][a-z0-9_-]*$`, rejecting prose, spaces, parentheses, arrows, and slashes.
- `upsert_path` supports `direct_entry` (`bool`), `focus_screen`, `conditions`, and `tags`; preserves existing `steps` when updating metadata without `--steps-json`; requires `len(effective_steps) >= 1` with non-empty valid `from_screen` and `to_screen` on every step; enforces `entry_screen == effective_steps[0]["from_screen"]` (normalizing `direct_entry = False` when `entry_screen == root_screen`); verifies `entry_screen` is reachable from `root_screen` across existing paths unless `direct_entry=True`; and validates step-chain closure (`step[i].from_screen` reachable from `prior_reachable | {entry_screen, previous to_screens}`) plus non-stranding of downstream non-`direct_entry` paths.
- `record_defect` never auto-creates screens; any non-empty `scene_screen` must exist in `screens[]` and belong to the target path's traversed screen set, and any non-None `step_index` must satisfy `1 <= step_index <= len(path.steps)`.
- `set-root-screen`, `delete-screen`, `delete-path`, and `validate` provide safe lifecycle management without manual JSON edits, and `summarize_map` reports `root_screen`, `valid`, `connected_components`, `unreachable_screens`, `orphan_screens`, `direct_entry_paths`, and `empty_step_paths`.

## AR-8: Root-Anchored Sugiyama Layout and Minimal Dashed Bridging (`build_report.py`)

- `build_report()` runs `exploration_map.validate_map_data(raw_map)` unconditionally before packaging, failing with actionable diagnostics on missing `root_screen`, disconnected components, unreachable screens, empty-step paths, or invalid `scene_screen` references, and asserts `len(model["graph_layout"]["nodes"]) == model["stats"]["screens_total"]`.
- `_compute_layered_graph_layout(screens, paths, root_screen=...)` never synthesizes screen nodes from `defect.scene_screen` (attributing counts to `scene_screen` if present, else `focus_screen`, else `entry_screen`) and deduplicates `self_loops` per screen (`path_ids`, `actions`).
- Minimal `direct_entry` bridging computes `solid_reachable` via forward BFS from `root_screen` over `transition` edges (`u != v`). For screens outside `solid_reachable`, SCC condensation over solid edges identifies source SCCs reachable only via `direct_entry`, injecting one `edge_kind = "direct_entry"` bridge `(root_screen, entry)` per non-solid source SCC (suppressing bridges once `entry_screen` becomes solid-reachable from `root_screen`).
- Stage-1 DFS populates `raw_adj[u]` with all `transition` edges strictly before `direct_entry` edges, places `root_screen` first in `dfs_seeds` and Stage-2 `zero_q`, exempts `root_screen` from root compaction (`u != root_screen`), and asserts `len(edge_chains) == len(dag_edges)` so zero edges are dropped. Both `build_report()` and `_render_offline_html()` forward `root_screen` into `_compute_layered_graph_layout`.

## AR-9: Tolerant Legacy Run Discovery and Fallback Counters (`serve_reports.py`)

- `discover_runs()` keeps tolerant read-only JSON loading via `_read_json_safe()` and never executes single-root strict validation across historical session directories.
- Fallback counts compute `screens_total` from `list` or `dict` `screens` payloads and aggregate `defects_total`, `defects_fixed`, `defects_static`, and `defects_motion` across `paths[*]["defects"]` when top-level `defects` is absent.

## AR-10: Structured `what_changed` Defect Schema, Copy Hygiene Guardrails, and Defect Card Rendering (`exploration_map.py`, `build_report.py`)

- **Schema & CLI (`core/scripts/exploration_map.py`)**:
  - Defect records carry a `"what_changed": list[str]` field (default `[]`), populated via `record_defect(..., what_changed: list[str] | None = None)` and CLI flags `--what-changed <bullet>` (repeatable) or `--what-changed-json '<json array>'`.
  - `validate_human_defect_text(text, field_name)` rejects test-runner log tokens and raw Dynamic Type enum identifiers (`Verified PASS`, `run-\d+`, `frame_\d+(?:\.png)?`, `UICTContentSizeCategory\w*`, and `Accessibility(?:M|L|XL|XXL|XXXL)`) across `title`, `what_changed`, `before_note`, and `after_note`.
  - `normalize_and_validate_what_changed(items)` strips optional leading bullet markers (`- `, `* `, bullet glyphs), requires `1` to `8` non-empty entries, enforces `validate_human_defect_text`, requires terminal sentence punctuation (`.`, `!`, `?`, or full-width equivalents), and rejects condition-first or past-background openings (`At ...`, `When ...`, `While ...`, `If ...`, `During ...`, `Previously ...`, `Before ...`, `In Landscape/Portrait/Dark/Light/Compact/Regular ...`, `Under ...`, `On iOS/iPadOS/macOS/iPhone/iPad ...`) so every bullet follows the Change-First, Condition-After structure.
  - Updating an existing defect preserves prior `what_changed` when `what_changed` is omitted and attaches `"prior_context": {"title": ..., "before_note": ...}` to the returned JSON object when transitioning an existing defect to `status == "fixed"` without writing non-JSON text to `stdout`.
  - `validate_map_data()` enforces human-facing text hygiene on every defect and runs `normalize_and_validate_what_changed()` whenever a defect carries a non-empty `what_changed` payload (or a non-list `what_changed` value).
- **Packaging & Offline HTML / Markdown Rendering (`core/scripts/build_report.py`)**:
  - `_package_session_data()` forwards `"what_changed"` into each defect payload, and `summary.md` renders `- **What Changed:**` sub-bullets when present alongside `- **Technical Change:**` and `- **Changed Files:**`.
  - `renderAnnotationLegendHtml(annotations)` filters to `ann.source !== 'diff'` so automatic pixel-diff boxes never produce generic `Pixel diff #N` chips beneath media while `.compare-toolbar` retains the `Pixel Diff` overlay toggle and on-media dashed boxes.
  - `renderDefectCardHtml()` replaces dual-column `Before` / `After` text blocks and inline `Fix Summary:` with `.what-changed-block` (`<ul class="what-changed-list">`, with legacy log-prefix stripping and Dynamic Type humanization when `what_changed` is empty) followed by a collapsed-by-default `<details class="impl-details changed-files">` disclosure combining `Technical Change` and `Changed Files`.

## AR-11: Mobile Native-Map Gesture Engine, Inertial Viewport Physics, and In-Map Screen Inspector (`build_report.py`)

- **Viewport Animation & Clamping (`build_report.py` inline runtime)**:
  - `stopMapAnimations()` immediately cancels any active zoom animation (`mapAnimRaf`) or inertial flick loop (`mapInertiaRaf`) on `pointerdown`, `wheel`, or toolbar button input so users can interrupt motion from its exact live `(scale, tx, ty)` state.
  - `clampMapTransform(scale, tx, ty)` enforces scale bounds (`[min(0.18, mapFitScale * 0.75), 3.0]`) and generous soft viewport margins so the graph never flies off-screen while remaining freely pannable.
  - `animateMapTransformTo(target, durationMs)` interpolates `(scale, tx, ty)` over `requestAnimationFrame` with cubic-out easing (`1 - (1 - u)^3`), updating both `#map-stage-transform` and the `#map-viewport` coordinate dot-grid `backgroundPosition` inside `applyMapTransform()`.
- **Gesture State Machine (`wireMapViewport`)**:
  - Tracks single-pointer pan with an `85ms` velocity ring buffer (`velocitySamples`) that triggers exponential-decay inertia (`0.92` per `16ms`) when flick release speed reaches `>= 0.14 px/ms`.
  - Disambiguates single tap vs. double tap (`DBL_TAP_MS = 240`, `DBL_TAP_PX = 32`) and one-thumb double-tap + vertical drag (`>= 6px` movement on second tap -> continuous `startScale * exp(dy * 0.0085)` zoom around the second-tap anchor) using a `require(toFail:)` deferred single-tap timer (`pendingTap`) rather than firing Tap 1 eagerly and rolling back state.
  - When a mobile or touch pointer completes Tap 1 (`pointerup` with `moved < 6px`), `wireMapViewport()` schedules `commitSingleTap(tapRecord)` after `240ms` (`setTimeout`) while showing `.map-node-pressing` feedback only during active contact; a compatible second `pointerdown` (`<= 240ms`, `<= 32px`, matching `screenId`) clears `pendingTap` immediately so double-tap (`focusMapNode` / `doubleTapMapCanvas`) and `one_thumb_zoom` run with zero Tap-1 side effects.
  - Early failure clears `pendingTap` immediately: a two-finger pinch (`beginPinch`), `pointercancel`, or `setMapMode('hidden')` (`clearPendingMapTap()`) aborts the pending tap without committing, whereas a distant or different-node single-pointer `pointerdown` flushes the prior `pendingTap` immediately before tracking the new touch as Tap 1.
  - On mobile (`!isDesktop()`), `commitSingleTap` opens or updates `#map-node-sheet` (`selectMobileMapNode`) on node taps and dismisses `#map-node-sheet` / `#map-mobile-legend-popover` on empty canvas taps; on wide touch viewports (`isDesktop() && pointerType === 'touch'`), `commitSingleTap` calls `activateDesktopMapNode(sid)` on node taps; on desktop mouse (`isDesktop() && pointerType === 'mouse'`), existing `0ms` `.map-node` `click` cycling in PiP, `fullscreen -> pip` navigation, empty-canvas `dblclick`, and flick inertia remain unchanged.
- **WebKit and Mobile Visual-Viewport Zoom Isolation (`build_report.py`)**:
  - Non-inherited CSS `touch-action` rules assign `touch-action: none` to `.map-view`, `.map-viewport`, `.map-stage-transform`, `#exploration-svg`, and `#exploration-svg *`, while assigning `touch-action: manipulation` to `.map-toolbar`, `.mobile-dock`, `.map-node-sheet`, `.map-mobile-legend-popover`, and their descendants.
  - `setMapMode()` and the window `resize` listener toggle `body.map-fullscreen-open` (`overflow: hidden; overscroll-behavior: none;`) during mobile fullscreen map mode without mutating `document.body` to `position: fixed; top: -scrollY`, preventing viewport chrome shifts when opened from a scrolled Review stage.
  - `wireMapViewport()` attaches non-passive `touchend` (preventing default on targets outside `button, select, a, input, label, summary`), `touchmove` (during mobile fullscreen), `dblclick`, and `gesturestart` / `gesturechange` / `gestureend` listeners on `#map-view` and `#mobile-dock` so iOS WebKit's `WKDeferringGestureRecognizer` cancels native `WKScrollView` smart-zoom even when Tap 1 replaces `svg.innerHTML`.
  - Touch pointer taps (`e.pointerType === 'touch'`) on wide touch viewports (`isDesktop() === true`, such as iPad) are also dispatched directly inside `endPointer` (`activateDesktopMapNode` on single tap; `focusMapNode` / `doubleTapMapCanvas` on double tap) so `touchend` default prevention never blocks iPad node taps while desktop mouse clicks continue through existing `.map-node` `click` handlers unchanged.

## AR-15: Session-vs-Round Provenance, Retroactive Round Reconstruction, and Sessions Hub (`exploration_map.py`, `refine_controller.py`, `build_report.py`, `serve_reports.py`)

```mermaid
flowchart TD
    C["refine_controller.py (state.json: rounds + waves)"] --> R["build_report.py (_reconstruct_session_rounds)"]
    E["exploration_map.py (exploration_map.json: shared map + rounds + defect.round_id)"] --> R
    M["run-<N>/run_manifest.json"] --> R
    R --> O["MODEL.rounds + MODEL.stats (rounds_total, rounds_refined)"]
    O --> H["serve_reports.py (Sessions Hub RG-6 + /runs/ & /sessions/ routes)"]
```

- **Shared Map with Round Provenance (`exploration_map.py` & `refine_controller.py`)**:
  - Each Session keeps one shared `exploration_map.json` (`root_screen`, `screens[]`, `paths[]`) across all rounds of that AutoRefine skill invocation.
  - `exploration_map.py` supports an optional top-level `"rounds": list[dict]` inventory (`upsert_round` / CLI `record-round`) and optional `--round-id` / `--wave` arguments on `record-defect`, `record-baseline`, and `record-final` (preserving `round_id` across partial defect updates and validating any non-empty `path_id` references in `rounds[]` inside `validate_map_data` while tolerating legacy maps without `rounds`).
  - `refine_controller.py` extends `start-round` and `record-round` with optional `--path-id`, `--run-dir`, and `--defect-ids` fields in `state.json`, carrying `path_id` and `run_dir` forward from `active_rounds[round_id]` and opportunistically syncing round metadata into `<session_dir>/exploration_map.json` when present.
- **Deterministic Multi-Tier Round Reconstruction (`build_report.py`)**:
  - `_reconstruct_session_rounds(session_dir, raw_map, packaged_paths)` merges `state.json["rounds"]` (plus wave commit SHAs from `state.json["waves"]`), `raw_map.get("rounds")`, and explicit `defect.round_id` entries into an ordered list of canonical rounds (`Round 1..N`).
  - Every defect is attributed to its originating round using a five-tier precedence chain so existing 24-hour sessions without `defect.round_id` reconstruct cleanly upon `build_report.py` rebuild:
    1. Explicit `defect["round_id"]`;
    2. Explicit `defect_id` membership in `round["defect_ids"]`;
    3. Capture `run-<N>` directory correlation matching `defect.after` (then `defect.before`) `frame` / `video` / `run_dir` against `round["audited_frames"]` and `round["run_dir"]`;
    4. Timestamp window correlation matching `defect["updated_at"]` / `defect["created_at"]` against `(prev_round.recorded_at, round.recorded_at + 15s]`;
    5. Fallback synthesis grouping by distinct `run-<N>` capture indices or exploration paths when neither `state.json["rounds"]` nor `raw_map["rounds"]` is present.
  - Clean-pass rounds (`0` attributed defects) resolve their exercised `path_ids` from explicit `round.path_id`, `run-<N>` matches on `path.baseline` / `path.final`, `path_id` mentions in `round.notes`, or snapshot `recorded_at` timestamps.
  - `MODEL` and `manifest.json["stats"]` emit `rounds_total` and `rounds_refined` alongside `MODEL.rounds`, and the inline client runtime powers `By Round` (`Refined` / `All`), `#filter-round`, `[data-jump-round]`, and guarded `ArrowUp` / `ArrowDown` navigation across `By Round`, `By Path`, and `All Issues`.
- **Sessions Hub Catalog and Compatible Routing (`serve_reports.py`)**:
  - `discover_runs()` populates `stats.rounds_total` and `stats.rounds_refined` from `manifest.json["stats"]` with tolerant fallback to `state.json["rounds"]` and `exploration_map.json["rounds"]`.
  - `_render_hub_html()` renders `Session Catalog List` (`RG-6`) with `Sessions` headings, per-session round badges, and `ArrowUp` / `ArrowDown` + `Enter` keyboard navigation while preserving `.auto-refine/runs/<session_id>/` on disk, `/runs/<session_id>/` canonical URLs, and `/sessions/<session_id>/` + `/api/sessions` HTTP aliases.
