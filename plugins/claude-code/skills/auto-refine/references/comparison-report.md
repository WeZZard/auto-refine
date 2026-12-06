# Offline Before / After Comparison Report (`build_report.py`)

Every `auto-refine` session produces a **100% offline, self-contained comparison deliverable** under `<session_dir>/report/` so humans can immediately see what exploration paths were covered and what visually or dynamically improved.

## 1. Evidence Capture Contract (During Optimization)

To ensure clean Before/After comparisons survive intermediate retries and raw-frame pruning:

1. **Entrance Baseline (First Capture Only):**
   - Immediately after the first capture of an exploration path, save the first settled frame of the path's target scene (`focus_screen`, or `entry_screen` when testing the starting screen itself) as the path baseline. `record-baseline` preserves the first snapshot automatically across retries unless `--force` is passed.
   ```bash
   python3 "$SKILL_SCRIPTS/exploration_map.py" record-baseline \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --round-id "round_01" \
     --overview-frame "$run_dir/slices/case_a/visual/frame_00010.png" \
     --run-dir "$run_dir" --case-id "case_a" \
     --note "Initial entrance state before fixes"
   ```
2. **Per-Defect Before Evidence (Before Editing Code):**
   - When the visual auditor identifies a defect, record its `before` evidence immediately before changing application code (attaching `--annotations-json` with normalized `[0..1]` defect regions—preferring normalized Accessibility Tree element bounds when available, otherwise `visual-auditor` bounding boxes—so the report pinpoints exact glitches; if omitted, `build_report.py` falls back to automatic pixel-diff region detection when Before/After frames share aspect ratio):
   - For **static layout / contrast / truncation** issues (`--category static`): attach `--before-frame` and a plain-language `--before-note` describing only what is visible on screen (never source identifiers, `run-N`, `frame_NNNNN.png`, or raw enum suffixes like `AccessibilityL`—use human-readable terms such as `Accessibility Large`).
   - For **motion / transition / gesture** issues (`--category motion`): attach both a key freeze-frame (`--before-frame`) and the recorded video + clip range (`--before-video`, `--before-start`, `--before-end`).
   ```bash
   python3 "$SKILL_SCRIPTS/exploration_map.py" record-defect \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --defect-id "sheet_toolbar_overlap" \
     --round-id "round_01" --wave 1 \
     --title "Bottom toolbar overlaps rising comment sheet" \
     --category motion --severity high --status open \
     --scene-screen "comment_sheet" --step-index 2 \
     --before-frame "$run_dir/slices/case_a/window_7/frame_00342.png" \
     --before-video "$run_dir/cases/case_a/video.mp4" \
     --before-start 20.0 --before-end 21.1 \
     --before-note "Bottom toolbar pill stays visible while comment sheet rises." \
     --annotations-json '[{"x": 0.31, "y": 0.02, "w": 0.36, "h": 0.05, "label": "Lingering toolbar pill", "side": "both"}]'
   ```
3. **Per-Defect After Evidence, `What Changed` Bullets & Entrance Final (After Fix Verified):**
   - If tracking intermediate failed fix attempts before a clean pass, record them with `exploration_map.py record-defect --status fail ...`. Once re-capture and blind visual audit pass, attach `after` evidence and structured `--what-changed` bullets on the same `defect_id` (existing `before` evidence is preserved automatically) and record the path's `final` entrance snapshot + `passed` status.
   - **Mandatory `What Changed` Writing Rules (`--what-changed`, repeatable 1–3 bullets):**
     - Write each bullet in **Change-First, Condition-After** clause order: start directly with `[UI Element + Concrete Visual Change]`, then state `[Resolved Visual Outcome + Triggering Condition]` (`at ...`, `when ...`, `in ...`). Never open with `"At ..."`, `"When ..."`, `"In Landscape..."`, `"Under ..."`, or `"Previously..."`.
     - Write every bullet as a **concise, grammatically complete sentence** ending with terminal punctuation (`.`).
     - Use **simple, plain language** and **standard UI terminology** (`Accessibility Large`, `capsule button`, `bottom sheet`, `gradient fade mask`, `page indicator dots`). Never include `Verified PASS`, `run-N`, `frame_NNNNN.png`, raw enum suffixes (`AccessibilityL`, `UICTContentSizeCategory*`), or internal source symbols in `--title`, `--before-note`, or `--what-changed`.
     - Put code-level implementation changes, layout constants, and source paths exclusively into `--fix-summary` and `--changed-files` (rendered inside the collapsed-by-default `Implementation Details` disclosure).
   ```bash
   python3 "$SKILL_SCRIPTS/exploration_map.py" record-defect \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --defect-id "sheet_toolbar_overlap" \
     --status fixed \
     --after-frame "$run_dir/slices/case_a/window_7/frame_00340.png" \
     --after-video "$run_dir/cases/case_a/video.mp4" \
     --after-start 19.8 --after-end 20.9 \
     --what-changed "The bottom toolbar pill now fades out cleanly before the comment sheet rises into the lower viewport." \
     --what-changed "Toolbar chrome no longer overlaps the comment sheet edge during the presentation transition." \
     --fix-summary "Fade bottom pill out over 35ms before sheet presentation." \
     --changed-files "Apple/Apps/iOS/Sources/DetailViewController.swift"

   python3 "$SKILL_SCRIPTS/exploration_map.py" record-final \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --overview-frame "$run_dir/slices/case_a/visual/frame_00010.png" \
     --run-dir "$run_dir" --case-id "case_a"

   python3 "$SKILL_SCRIPTS/exploration_map.py" set-path-status \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --status passed
   ```

## 2. Building the Offline Report

Run `build_report.py` at every wave checkpoint and during final wrap-up:

```bash
python3 "$SKILL_SCRIPTS/build_report.py" --session-dir "$session_dir"
```

Outputs under `<session_dir>/report/`:
- `index.html`: **100% offline** interactive report (no external CDNs or network requests) featuring:
  - **Three Navigation Modes & Per-Round Isolation:** switch freely between **By Round** (`Refined` rounds filter active by default with a one-click `All` toggle to inspect 0-defect clean audit rounds, isolating what each round refined over the session's single shared Exploration Map), **By Exploration Path** (interactive Visual Exploration Map graph + Entrance Overview + cumulative fixed issues), and **All Fixed Issues** (filterable by category, status, round, and path, with direct jump badges to each round or exploration path). Pressing `ArrowUp` and `ArrowDown` steps sequentially across items in the active navigation mode.
  - **Mobile Exploration Map Gestures & Inspector Sheet (`<= 700px`):** matches native mobile map/photo interaction ergonomics while inheriting the report's quiet monochrome chrome — touch single-tap uses iOS-style `require(toFail:)` disambiguation (`240ms` double-tap failure window) so double-tap node focus/reset, empty-canvas zoom/reset, and one-thumb double-tap-drag zoom execute with zero Tap-1 side effects while dedicated UI buttons keep `0ms` click latency; single-tap a screen node to select it and reveal a docked bottom inspector sheet (`Focus`, `Next Path`, `Open Path ->`) without navigating away from the map; pinch-to-zoom; and interruptible inertial flick panning. Browser visual-viewport zoom is isolated across `#map-view` and `#mobile-dock` so double-tapping zooms only the map canvas while keeping `.map-toolbar` and `.mobile-dock` fixed at `1.0` scale.
  - **Dedicated Right Exploration Steps Panel & Mobile Menu:** on wide desktop viewports (`>= 1280px` wide for phones, `>= 1440px` wide for tablets/desktops), **Exploration Steps** renders in a dedicated third panel on the far right (automatically collapsing into an accessible header drawer button on narrower windows such as 13-inch laptops, with manual hide/expand). On mobile (`<= 700px`), the header button to the right of the Info and Theme buttons opens the Exploration Steps drawer, and selecting a defect in **All Fixed Issues** highlights its parent path step.
  - **Entrance Overview (Pixel-Diff-Gated):** shows what the path's target scene (`focus_screen`, falling back to `entry_screen`) looks like while preserving single-root step topology (`entry_screen == steps[0].from_screen`). When only one snapshot exists or the baseline and final entrance frames show zero visual pixel difference (`_frames_visually_differ`), it renders a single clean scene-preview image with no Before/After toggle; when the entrance frame changed after fixes, it unlocks Before/After comparison.
  - **Physical & Stage-Bounded Media Sizing (`device_display`):** simulator captures record `device_display` physical size metadata (`screen_width_in`, `screen_height_in`, `ppi`) from CoreSimulator `capabilities.plist` (or pixel-dimension table lookup). On desktop, screenshots and videos are sized to match the target device's physical dimensions at the default Retina reference density (`110 CSS px/in`, customizable per display in `localStorage`) while clamping uniformly (`min(1.0, W_avail / W_phys, H_avail / H_phys)`) to fit inside the available middle stage pane without overflowing smaller laptop displays.
  - **Static Comparison:** interactive wipe slider, side-by-side layout, interactive pan/pinch-to-zoom lightbox, dual-source annotation overlays (**AI Audit** solid orange/green circular badges `1`, `2` recorded via `--annotations-json` with clickable bottom semantic callout chips, plus **Pixel Diff** dashed cyan boxes `Δ1`, `Δ2` controlled via the toolbar `Pixel Diff` toggle without cluttering the bottom chip row with unlabelled `Pixel diff #N` pills), a bullet-point **What Changed** summary in Change-First, Condition-After order, and a collapsed-by-default **Implementation Details** disclosure (`fix_summary` + `changed_files`).
  - **Motion Comparison:** displays the side-by-side stitched MP4 (`compare.mp4`, with independently toggleable **AI Audit** / **Pixel Diff** annotations overlaid directly on the video, interactive region legend, and `0.25x` / `0.5x` / `1x` slow-motion playback), without redundant static screenshots underneath when video evidence is present.
- `summary.md`: concise Markdown summary with relative links into `media/`.
- `media/`: self-contained copy of all packaged Before/After screenshots and clips (preserved safely when raw recording dumps are pruned).
- `.auto-refine/latest-report.html`: offline relative redirect pointing to the latest session's `report/index.html`.

---

## 3. Project Sessions Hub & Streaming Media (`serve_reports.py`)

While `<session_dir>/report/index.html` remains 100% functional as an offline `file://` bundle, serving reports over HTTP enables progressive **HTTP Byte Range (`206 Partial Content`)** video streaming on desktop and mobile devices without waiting for full `.mp4` downloads, and provides a shared **Project Sessions Hub** across historical AutoRefine invocations in a project.

```bash
python3 <scripts_dir>/serve_reports.py ensure \
  --runs-root .auto-refine/runs \
  --session "<session_id>"
```

- **Singleton Per Project:** One server process is reused for all sessions under the same `--runs-root`, tracked in `<runs_root>/../server.json` (PID + deterministic per-project port) and verified via `GET /__health`. Re-running `ensure` on subsequent `/auto-refine` sessions reuses the running server instead of spawning duplicates.
- **Routes:**
  - `GET /`: **Project Sessions Hub** listing every historical AutoRefine session under `--runs-root` sorted newest-first, with round/refined badges, search filtering, `ArrowUp` / `ArrowDown` + `Enter` keyboard selection, and pass/fix metrics.
  - `GET /latest`: `302 Found` redirect to the newest session's `/runs/<session_id>/`.
  - `GET /runs/<session_id>/...` (and alias `GET /sessions/<session_id>/...`): serves that session's `report/` bundle with `Accept-Ranges: bytes`, `206 Partial Content` streaming for `.mp4` clips, `Cache-Control: no-store` on HTML/JSON, and strict `os.path.realpath` containment. When loaded via `/runs/<session_id>/` or `/sessions/<session_id>/`, the report header displays a `← All Sessions` link back to `/` (hidden when opened offline via `file://`).
  - `GET /api/runs`, `GET /api/sessions`, and `GET /__health`: machine-readable session catalog and health status.
- **Lifecycle CLI:** `ensure`, `status`, and `stop` all accept `--runs-root` (and optional `--json`).
