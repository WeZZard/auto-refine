# Offline Before / After Comparison Report (`autorefine.py report build` & `autorefine.py defects`)

Every `auto-refine` session produces a **100% offline, self-contained comparison deliverable** under `<session_dir>/report/` built from `exploration_map.json`, `behaviors.json`, `defects.json`, `brief.json`, and committed baseline divergences.

## 1. Evidence Capture Contract (During Optimization)

To ensure clean Before/After comparisons survive intermediate retries and raw-frame pruning:

1. **Initial Edge Capture (First Capture Only):**
   - Immediately after the first verified capture of an edge, attach `initial_capture` (and `source_capture` when comparing against a prototype) via `autorefine.py exploration-map record-capture`. `initial_capture` is preserved across retries unless `--overwrite` is passed.

   ```bash
   python3 "$SKILL_SCRIPTS/autorefine.py exploration-map" record-capture \
     --map "$session_dir/exploration_map.json" \
     --edge-id "e1" --slot initial_capture \
     --capture-json '{"run_dir":"run-1","case_id":"e1","frames":["run-1/slices/e1/window_1/frame_00010.png"],"settled_frame":"run-1/slices/e1/window_1/frame_00010.png"}'
   ```

2. **Per-Defect Before Evidence (`autorefine.py defects record` Before Editing Code):**
   - When `visual-auditor` or `behavior-judge` confirms a defect, record it in `<session_dir>/defects.json` immediately before changing product code, referencing every affected `--node-ids`, `--edge-ids`, and `--behavior-ids`:
   - For **static** defects (`--category static`): attach `--before-frame`, `--before-annotations-json`, and a plain-language `--before-note` describing only visible UI behavior.
   - For **motion** defects (`--category motion`): attach both a freeze-frame (`--before-frame`) and the recorded video clip window (`--before-video`, `--before-start`, `--before-end`).
   - Attach `--source-frame` when comparing against a prototype so the offline report renders a 3-up `Prototype | Before | After` view.

   ```bash
   python3 "$SKILL_SCRIPTS/autorefine.py defects" record \
     --session-dir "$session_dir" \
     --defect-id "toolbar_clip" \
     --round-id "round_01" --wave 1 \
     --title "Toolbar action pills clip at narrow window widths" \
     --category static --severity high --status open \
     --node-ids "s2" --behavior-ids "detail_adapts_dark_compact" \
     --source-frame "source/captures/e2/settled.png" \
     --before-frame "run-1/slices/e2/visual/frame_00043.png" \
     --before-note "Rightmost toolbar pills clip against the trailing window edge." \
     --before-annotations-json '[{"x": 0.62, "y": 0.02, "w": 0.35, "h": 0.07, "label": "Clipped pills"}]'
   ```

3. **Per-Defect After Evidence, `What Changed` Bullets & Final Edge Capture (After Fix Verified):**
   - After fixing, re-capturing, and passing blind evaluation, update the same `defect_id` with `--status fixed`, `--after-frame` (and `--after-video`/`--after-start`/`--after-end` for `motion`), 1–3 concise plain-language `--what-changed` bullets (starting with the UI element and concrete visual change, ending with a period), `--fix-summary`, and `--changed-files`.
   - Then attach `final_capture` and set the edge `passed` on `exploration_map.json`:

   ```bash
   python3 "$SKILL_SCRIPTS/autorefine.py defects" record \
     --session-dir "$session_dir" \
     --defect-id "toolbar_clip" \
     --status fixed \
     --after-frame "run-3/slices/e2/visual/frame_00070.png" \
     --what-changed "Toolbar action pills now collapse spacing cleanly at narrow window widths." \
     --fix-summary "Switch toolbar stack spacing to compact breakpoint below 820pt." \
     --changed-files "Sources/DetailToolbarView.swift"

   python3 "$SKILL_SCRIPTS/autorefine.py exploration-map" record-capture \
     --map "$session_dir/exploration_map.json" \
     --edge-id "e2" --slot final_capture \
     --capture "run-3/slices/e2/visual/frame_00070.png"

   python3 "$SKILL_SCRIPTS/autorefine.py exploration-map" set-edge-status \
     --map "$session_dir/exploration_map.json" \
     --edge-id "e2" --status passed
   ```

## 2. Building the Offline Report & Streaming Hub

Run `autorefine.py report build` at every wave checkpoint and during final wrap-up:

```bash
python3 "$SKILL_SCRIPTS/autorefine.py report build" --session-dir "$session_dir"
```

Outputs under `<session_dir>/report/` (staged into an immutable generation directory `report/generations/<gen_id>/` and committed atomically via a pure JSON pointer `report/current.json` with zero symlinks, so any mid-build failure leaves the previously published report and its media completely intact):

- `current.json`: atomic JSON pointer naming the active `generation_id`, `generation_dir`, `index_html`, `summary_md`, `manifest_json`, `media_dir`, `stats`, and `published_at`.
- `generations/<gen_id>/index.html`: 100% offline interactive report projecting `exploration_map.json` v2 state nodes onto screens, packaging all `defects.json` screenshots/clips and annotations, and rendering `behaviors.json` checklists and committed baseline divergences.
- `generations/<gen_id>/summary.md`: concise Markdown summary with relative links into `media/`.
- `generations/<gen_id>/media/`: self-contained immutable copy of all packaged screenshots and stitched H.264 clips for that generation.
- `index.html` and `.auto-refine/latest-report.html`: offline relative HTML redirects pointing to the active generation's `index.html`.

Start or reuse the per-project HTTP Range streaming hub via (which resolves `report/current.json` dynamically and computes file metadata via `os.fstat()` on the opened file descriptor):

```bash
python3 <scripts_dir>/autorefine.py report ensure \
  --runs-root .auto-refine/runs \
  --session "<session_id>"
```
