# Auto Refine Engineering Backlog

This backlog archives lower-level capture, timestamping, pruning, and throughput optimizations identified during extended iPadOS simulator campaigns (for example, the 16-run iPadOS refinement session on `HEAD 547a0a4`). They are tracked separately from the user-facing Exploration Path and Before/After Comparison Report work so they can be prioritized cleanly in follow-up engineering milestones.

## 1. B-Frame Variable Frame Rate Timestamp Alignment (`extract_frames.py`, `prepare_audit_jobs.py`) [Resolved in v0.2.0]

- **Symptom:** On H.264 recordings produced by `xcrun simctl io ... recordVideo` with B-frames and an initial multi-second static hold, `ffprobe -show_entries frame=best_effort_timestamp_time` falls back to `pkt_dts_time` whenever two consecutive decoded frames share an identical quantized `pts_time`.
- **Observed Impact:** Occurred in 8 of 16 simulator runs (`run-3`, `run-5`, `run-6`, `run-8`, `run-10`, `run-12`, `run-15`, `run-16`), shifting sliced windows by `2.15s` to `4.57s` and collapsing late windows into single frames, whereas `frame=pts_time` remained monotonic and matched `ffmpeg` `select='between(n,...)'` frame order across all 16 runs.
- **Status (`v0.2.0`):**
  - **Implemented:** `extract_frames.read_decoded_frame_table` reads `frame=pts_time,pict_type` directly without `best_effort_timestamp_time` fallbacks. `extract_frames.extract_fixed_fps_window_slice` and `prepare_audit_jobs.py` map `CLOCK_UPTIME_RAW` intervals onto a 0-based fixed-FPS grid, extract each window `[min_coded .. max_coded]` with hard-linked hold frames (`link_or_copy_file`), and emit per-frame metadata in `audit_plan.json`.
  - **Follow-Up Refinements Completed:** `extract_frame_slice` now uses `setpts=N`, `extract_frames.extract_coded_frame_set` decodes all required continuity and settled coded frames per case video in a single `ffmpeg` pass before linking into `slices/<case_id>/...`, and `extract_frames.py` CLI writes a `"frames"` metadata array into `frame_map.json`.

## 2. iOS Blinking Caret Filtering (`core/probes/ios/AutoRefineContinuityProbe.m`) [Resolved]

- **Symptom:** While `AutoRefineMacContinuityProbe.m` filters out text insertion indicators and carets (`isIgnoredIndicatorSubtree`), `AutoRefineContinuityProbe.m` previously filtered only `UIActivityIndicatorView` (`isActivityIndicatorSubtree`).
- **Observed Impact:** When a text view is focused during a scenario (e.g., New Comment sheet), the 1 Hz cursor blink emits repeated 1-tick `update` windows (`duration_sec = 0.000`), creating unnecessary 1–2 frame audit jobs.
- **Resolution:** Replaced `isActivityIndicatorSubtree` with `isIgnoredIndicatorSubtree` in `AutoRefineContinuityProbe.m` (filtering `UIActivityIndicatorView`, `TextInsertionIndicator`, `InsertionIndicator`, `TextCursorView`, `CursorView`, `TextSelectionView`, `UITextRangeView`, `_UITextCursor`, and case-insensitive `caret` subtrees inside both `isLayerEffectivelyVisible` and `inspectLayerSubtree`), and added configurable `update`-only micro-window filtering (`--min-update-window-sec`, `--no-filter-micro-update-windows`) in `prepare_audit_jobs.py`.

## 3. Archive & Pruning Topology Alignment (`core/scripts/archive_wave.py`) [Resolved in v0.2.0]

- **Symptom:** `archive_wave.py` expects `<round_dir>/frames/raw`, `<round_dir>/frames/selected`, and `<round_dir>/slices`, flattening archived frames by basename. Modern session captures store outputs under `<session_dir>/run-<N>/cases/<case_id>/` and `<session_dir>/run-<N>/slices/<case_id>/`.
- **Observed Impact:** Multi-attempt sessions accumulate tens of gigabytes of unpruned PNGs across failed retry runs (`53.2 GB` across 16 runs) when wave archiving skips mismatched directories, and flattening by basename risks collisions across multiple cases.
- **Status (`v0.2.0`):**
  - **Implemented:** `archive_wave.py` traverses `slices/`, `cases/<case_id>/frames/`, `frames/raw/`, and `frames/selected/`, archives frames into `audited/<case_id>/` subdirectories (without legacy root hard links), and supports `--prune-rounds` and `--prune-videos` while leaving `report/` and `exploration_map.json` untouched. `refine_controller.py` and `record_ios_probe.py` now also auto-create `.auto-refine/.gitignore` (`*`) when initializing configs or sessions if absent.
  - **Follow-Up Refinements Completed:** `archive_wave.py` adds `--preserve-window-dirs` (`preserve_window_dirs=True`) to preserve `audited/<case_id>/<window>/` subdirectories while retaining backward-compatible defaults.

## 4. Controller & Capture CLI Ergonomics + Wall-Clock Timing (`refine_controller.py`, `record_ios_probe.py`) [Resolved in v0.2.0]

- **Symptom:** `refine_controller.py` and `record_ios_probe.py` / `record_macos_probe.py` do not share session/config context, and `record-round --duration-sec` is optional/manual, causing `avg_round_sec` to stay at its `180s` default when rounds actually take `60–210` minutes.
- **Status (`v0.2.0`):**
  - **Implemented:** `refine_controller.py` supports `--session-dir` (resolved to `state.json`), `init-config` / `validate-config`, `total_duration_sec` tracking across retries, and wall-clock `avg_round_sec` fallback in `compute_avg_round_sec` from `(max(recorded_at) - created_at) / len(history)` when `--duration-sec` is omitted. `record_ios_probe.py` provides `init-session` and `record-case` with `CLOCK_UPTIME_RAW` alignment.
  - **Follow-Up Refinements Completed:** `refine_controller.py` now provides `start-round` elapsed-time tracking, `--state-file` alias, `.auto-refine/active_session.json` pointer auto-discovery, and `--validate-audited-frames` existence checks; `record_ios_probe.py` and `record_macos_probe.py` `init-session` auto-read defaults from `.auto-refine/config.json`.

## 5. Long-Horizon Auditor Throughput (`prepare_audit_jobs.py`, `visual-auditor`) [Resolved]

- **Symptom:** Continuity windows of 40–119 frames run inside a single sequential 1-frame-per-turn `visual-auditor` instance (`183s–551s` per batch across 79 invocations in 6 hours).
- **Resolution:** Kept configurable `--hard-max-frames-per-window` splitting (default `120` for backward compatibility, recommending `--hard-max-frames-per-window 60` with overlap for parallel fan-out) and implemented `deduplicate_static_hold_frames` (`--dedup-static-holds`) in `prepare_audit_jobs.py` to collapse contiguous static runs (`>= 3` frames sharing `coded_index`) down to entry/exit boundary frames with hold-count annotations.
