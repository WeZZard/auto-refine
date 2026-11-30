# UI Capture Contract & Probe Frame Alignment

Use this reference when recording UI interactions with runtime instrumentation
and preparing lossless frame slices for blind `visual-auditor` inspection.

## 1. Session & Run Directory Layout

Each `(task-name, product-name, platform)` tuple runs in its own isolated
`auto-refine` instance and stores artifacts under:

```text
.auto-refine/runs/<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/
  state.json
  run-1/
    run_manifest.json
    cases/
      <case_id>/
        video.mp4
        recording_meta.json
        probe.jsonl
        test.log
    slices/
      <case_id>/
        window_<id>/frame_00001.png ...
        visual/frame_00001.png ...
    audit_plan.json
```

- Timezone token `<tz>` is `Z` for UTC or numeric `+HHMM` / `-HHMM` (no colons).
- Multiple platforms for the same product (e.g., `ios`, `ipados`, `macos`) MUST
  run in separate agent instances with separate session directories.

## 2. Synchronized Clock & Probe Events

- **Single monotonic clock (`CLOCK_UPTIME_RAW` / `CACurrentMediaTime()`)**:
  `record_ios_probe.py` records `record_start_media_time = time.clock_gettime(time.CLOCK_UPTIME_RAW)`
  the instant `xcrun simctl io <udid> recordVideo` prints `"Recording started"`.
- Inside the iOS target, `AutoRefineContinuityProbe.m` logs all events with
  `media_time = CACurrentMediaTime()`, using the exact same kernel monotonic clock:
  - `probe_init`
  - `window_start` (`window_id`, `media_time`, `reason`)
  - `signal_change` (`window_id`, `media_time`, `category`, `active` — tracks
    per-category handoffs across `touch`, `gesture`, `uiview_anim`, `ca_anim`,
    `ca_action`, `scroll`)
  - `window_end` (`window_id`, `start_media_time`, `end_media_time`,
    `close_media_time`, `duration_sec`, `tick_count`, `reasons`, `max_touches`,
    `max_gestures`, `max_scrolls`)

## 3. Coded-Frame Rounding (`floor` Start / `ceil` End)

`prepare_audit_jobs.py` maps each window `[start_media_time, end_media_time]` to
video time (`target_pts = probe_media_time - record_start_media_time`) and indexes
the actual decoded I/P/B frame table via `ffprobe` (`best_effort_timestamp_time`,
`pict_type`) with zero `-r` time resampling:

- **Start boundary (`floor`)**: largest coded frame index `i` with
  `pts[i] <= target_start_pts` (clamped to `0`).
- **End boundary (`ceil`)**: smallest coded frame index `j` with
  `pts[j] >= target_end_pts` (clamped to `N - 1`).
- **Static VFR tail reuse**: when VFR video emits no new frame before
  `close_pts` (`pts[j] > close_pts`), reuse `j - 1`, which is the actual
  displayed frame that held unchanged across `target_end_pts`.

## 4. Workload-Aware Job Packing

`prepare_audit_jobs.py` packs extracted slices into `audit_plan.json`:

- Normal `0.3s–0.7s` animations (`18–42` frames) and scroll sequences stay
  unbroken inside one auditor job.
- Heavy continuity windows (`>= 40` frames by default) each receive a dedicated
  `visual-auditor` job.
- Lighter items pack via First-Fit Decreasing up to `--target-frames-per-job 80`
  and `--max-cases-per-job 10`.
- Only extreme continuous windows above `--hard-max-frames-per-window 120` split
  into consecutive segments with a `2`-frame overlap at every boundary.
