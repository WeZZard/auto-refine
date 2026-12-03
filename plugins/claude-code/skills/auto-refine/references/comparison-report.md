# Offline Before / After Comparison Report (`build_report.py`)

Every `auto-refine` session produces a **100% offline, self-contained comparison deliverable** under `<session_dir>/report/` so humans can immediately see what exploration paths were covered and what visually or dynamically improved.

## 1. Evidence Capture Contract (During Optimization)

To ensure clean Before/After comparisons survive intermediate retries and raw-frame pruning:

1. **Whole-Path Baseline (First Capture Only):**
   - Immediately after the first capture of an exploration path, save its starting overview screenshot (and optional overview clip) as the path baseline. `record-baseline` preserves the first snapshot automatically across retries unless `--force` is passed.
   ```bash
   python3 "$SKILL_SCRIPTS/exploration_map.py" record-baseline \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --overview-frame "$run_dir/slices/case_a/visual/frame_00010.png" \
     --run-dir "$run_dir" --case-id "case_a" \
     --note "Initial state before fixes"
   ```
2. **Per-Defect Before Evidence (Before Editing Code):**
   - When the visual auditor identifies a defect, record its `before` evidence immediately before changing application code (optionally attaching `--annotations-json` with normalized `[0..1]` defect regions so the report pinpoints exact glitches; if omitted, `build_report.py` falls back to automatic pixel-diff region detection when Before/After frames share aspect ratio):
   - For **static layout / contrast / truncation** issues (`--category static`): attach `--before-frame` and a plain-language `--before-note`.
   - For **motion / transition / gesture** issues (`--category motion`): attach both a key freeze-frame (`--before-frame`) and the recorded video + clip range (`--before-video`, `--before-start`, `--before-end`).
   ```bash
   python3 "$SKILL_SCRIPTS/exploration_map.py" record-defect \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --defect-id "sheet_toolbar_overlap" \
     --title "Bottom toolbar overlaps rising comment sheet" \
     --category motion --severity high --status open \
     --scene-screen "comment_sheet" --step-index 2 \
     --before-frame "$run_dir/slices/case_a/window_7/frame_00342.png" \
     --before-video "$run_dir/cases/case_a/video.mp4" \
     --before-start 20.0 --before-end 21.1 \
     --before-note "Bottom toolbar pill stays visible while comment sheet rises." \
     --annotations-json '[{"x": 0.31, "y": 0.02, "w": 0.36, "h": 0.05, "label": "Lingering toolbar pill", "side": "both"}]'
   ```
3. **Per-Defect After Evidence & Whole-Path Final (After Fix Verified):**
   - Once re-capture and blind visual audit pass, attach `after` evidence on the same `defect_id` (existing `before` evidence is preserved automatically) and record the path's `final` overview snapshot + `passed` status:
   ```bash
   python3 "$SKILL_SCRIPTS/exploration_map.py" record-defect \
     --map "$session_dir/exploration_map.json" \
     --path-id "open_detail_and_comment" \
     --defect-id "sheet_toolbar_overlap" \
     --status fixed \
     --after-frame "$run_dir/slices/case_a/window_7/frame_00340.png" \
     --after-video "$run_dir/cases/case_a/video.mp4" \
     --after-start 19.8 --after-end 20.9 \
     --after-note "Bottom toolbar fades cleanly before sheet overlaps." \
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
  - **Dual Navigation Modes:** switch freely between **By Exploration Path** (interactive Visual Exploration Map graph + step trail + whole-path baseline/final + per-path defects) and **All Fixed Issues** (filterable flat list with direct jump back to each exploration path).
  - **Static Comparison:** interactive wipe slider, side-by-side layout, interactive pan/pinch-to-zoom lightbox, and dual-source annotation overlays: **AI Audit** (solid orange/green circular badges `1`, `2` recorded via `--annotations-json`, ON by default) and **Pixel Diff** (dashed cyan rounded-square badges `Δ1`, `Δ2` detected automatically from image diffs, independently toggleable and OFF by default whenever AI Audit annotations exist so mock-data variance does not clutter review).
  - **Motion Comparison:** displays the side-by-side stitched MP4 (`compare.mp4`, with independently toggleable **AI Audit** / **Pixel Diff** annotations overlaid directly on the video, interactive region legend, and `0.25x` / `0.5x` / `1x` slow-motion playback), without redundant static screenshots underneath when video evidence is present.
- `summary.md`: concise Markdown summary with relative links into `media/`.
- `media/`: self-contained copy of all packaged Before/After screenshots and clips (preserved safely when raw recording dumps are pruned).
- `.auto-refine/latest-report.html`: offline relative redirect pointing to the latest session's `report/index.html`.

---

## 3. Project Dev Server & Streaming Media (`serve_reports.py`)

While `<session_dir>/report/index.html` remains 100% functional as an offline `file://` bundle, serving reports over HTTP enables progressive **HTTP Byte Range (`206 Partial Content`)** video streaming on desktop and mobile devices without waiting for full `.mp4` downloads, and provides a shared hub across historical runs in a project.

```bash
python3 <scripts_dir>/serve_reports.py ensure \
  --runs-root .auto-refine/runs \
  --session "<session_id>"
```

- **Singleton Per Project:** One server process is reused for all runs under the same `--runs-root`, tracked in `<runs_root>/../server.json` (PID + deterministic per-project port) and verified via `GET /__health`. Re-running `ensure` on subsequent `/auto-refine` sessions reuses the running server instead of spawning duplicates.
- **Routes:**
  - `GET /`: **Project Runs Hub** listing every run under `--runs-root` sorted newest-first, with search filtering and pass/fix metrics.
  - `GET /latest`: `302 Found` redirect to the newest run's `/runs/<session_id>/`.
  - `GET /runs/<session_id>/...`: serves that session's `report/` bundle with `Accept-Ranges: bytes`, `206 Partial Content` streaming for `.mp4` clips, `Cache-Control: no-store` on HTML/JSON, and strict `os.path.realpath` containment. When loaded via `/runs/<session_id>/`, the report header displays a subtle `← All Runs` link back to `/` (hidden when opened offline via `file://`).
  - `GET /api/runs` and `GET /__health`: machine-readable run catalog and health status.
- **Lifecycle CLI:** `ensure`, `status`, and `stop` all accept `--runs-root` (and optional `--json`).
