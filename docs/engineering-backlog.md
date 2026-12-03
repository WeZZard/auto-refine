# Auto Refine Engineering Backlog

This backlog archives lower-level capture, timestamping, pruning, and throughput optimizations identified during extended iPadOS simulator campaigns (for example, the 16-run iPadOS refinement session on `HEAD 547a0a4`). They are tracked separately from the user-facing Exploration Path and Before/After Comparison Report work so they can be prioritized cleanly in follow-up engineering milestones.

## 1. B-Frame Variable Frame Rate Timestamp Alignment (`extract_frames.py`, `prepare_audit_jobs.py`)

- **Symptom:** On H.264 recordings produced by `xcrun simctl io ... recordVideo` with B-frames and an initial multi-second static hold, `ffprobe -show_entries frame=best_effort_timestamp_time` falls back to `pkt_dts_time` whenever two consecutive decoded frames share an identical quantized `pts_time`.
- **Observed Impact:** Occurred in 8 of 16 simulator runs (`run-3`, `run-5`, `run-6`, `run-8`, `run-10`, `run-12`, `run-15`, `run-16`), shifting sliced windows by `2.15s` to `4.57s` and collapsing late windows into single frames, whereas `frame=pts_time` remained monotonic and matched `ffmpeg` `select='between(n,...)'` frame order across all 16 runs.
- **Planned Follow-Up:**
  - Prefer `frame=pts_time` in `extract_frames.read_decoded_frame_table` (falling back to `best_effort_timestamp_time` only when `pts_time` is unavailable).
  - Replace `setpts=N/60/TB` in `extract_frame_slice` with `setpts=N` to eliminate `image2` non-monotonic muxer warnings on 30 fps streams.
  - Batch frame slicing in a single decode pass inside `prepare_audit_jobs.py` instead of spawning one `ffmpeg` process per window/frame.
  - Include a per-frame metadata array in `extract_frames.py`'s `frame_map.json`.

## 2. iOS Blinking Caret Filtering (`core/probes/ios/AutoRefineContinuityProbe.m`)

- **Symptom:** While `AutoRefineMacContinuityProbe.m` filters out text insertion indicators and carets (`isIgnoredIndicatorSubtree`), `AutoRefineContinuityProbe.m` currently filters only `UIActivityIndicatorView` (`isActivityIndicatorSubtree`).
- **Observed Impact:** When a text view is focused during a scenario (e.g., New Comment sheet), the 1 Hz cursor blink emits repeated 1-tick `update` windows (`duration_sec = 0.000`), creating unnecessary 1–2 frame audit jobs.
- **Planned Follow-Up:** Ignore system text cursor/selection indicator subtrees in `AutoRefineContinuityProbe.m` and add configurable filtering for 1-tick `update`-only micro-windows in `prepare_audit_jobs.py`.

## 3. Archive & Pruning Topology Alignment (`core/scripts/archive_wave.py`)

- **Symptom:** `archive_wave.py` expects `<round_dir>/frames/raw`, `<round_dir>/frames/selected`, and `<round_dir>/slices`, flattening archived frames by basename. Modern session captures store outputs under `<session_dir>/run-<N>/cases/<case_id>/` and `<session_dir>/run-<N>/slices/<case_id>/`.
- **Observed Impact:** Multi-attempt sessions accumulate tens of gigabytes of unpruned PNGs across failed retry runs (`53.2 GB` across 16 runs) when wave archiving skips mismatched directories, and flattening by basename risks collisions across multiple cases.
- **Planned Follow-Up:**
  - Teach `archive_wave.py` to traverse `run-<N>/cases/<case_id>/frames/` and `slices/<case_id>/`, preserve `<case_id>/<window>/` subdirectories under `audited/`, and support pruning failed intermediate `run-N` directories while never touching `report/` or `exploration_map.json`.
  - Auto-create `.auto-refine/.gitignore` (`*`) so target repositories do not need root `.gitignore` edits.

## 4. Controller & Capture CLI Ergonomics + Wall-Clock Timing (`refine_controller.py`, `record_ios_probe.py`)

- **Symptom:** `refine_controller.py` and `record_ios_probe.py` / `record_macos_probe.py` do not share session/config context, and `record-round --duration-sec` is optional/manual, causing `avg_round_sec` to stay at its `180s` default when rounds actually take `60–210` minutes.
- **Planned Follow-Up:**
  - Add `start-round` automatic wall-clock timing, `--state-file` alias, active session pointer resolution, and `--audited-frames` path validation in `refine_controller.py`.
  - Add convenience capture wrappers reading `.auto-refine/config.json` and active session state automatically.

## 5. Long-Horizon Auditor Throughput (`prepare_audit_jobs.py`, `visual-auditor`)

- **Symptom:** Continuity windows of 40–119 frames run inside a single sequential 1-frame-per-turn `visual-auditor` instance (`183s–551s` per batch across 79 invocations in 6 hours).
- **Planned Follow-Up:** Evaluate tighter `hard_max_frames_per_window` splitting (e.g., 45–60 frames with overlap) for parallel auditor fan-out and static-hold frame deduplication inside long windows.
