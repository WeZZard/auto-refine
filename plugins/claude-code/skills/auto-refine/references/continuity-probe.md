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
        window_<id>/frame_00000.png ...
        visual/frame_00000.png ...
    audit_plan.json
```

- Timezone token `<tz>` is `Z` for UTC or numeric `+HHMM` / `-HHMM` (no colons).
- Multiple platforms for the same product (e.g., `ios`, `ipados`, `macos`) MUST
  run in separate agent instances with separate session directories.

## 2. Synchronized Clock & Probe Events

- **Single monotonic clock (`CLOCK_UPTIME_RAW` / `CACurrentMediaTime()`)**:
  - **iOS / iPadOS (`record_ios_probe.py`)**: verifies `simctl bootstatus <udid> -b`, performs strict startup handshake waiting for `xcrun simctl io <udid> recordVideo` to print `"Recording started"` (`t_request_media_time <= record_start_media_time` via `time.clock_gettime(time.CLOCK_UPTIME_RAW)`), validates teardown exit status/stderr (`Invalid connection UUID`, etc.) and non-empty video + valid app-scoped `probe_init` (`bundle_id` present; non-app CLI tools skipped), and defers writing `recording_meta.json` until all checks pass. Inside the iOS target, `AutoRefineContinuityProbe.m` logs all events with `media_time = CACurrentMediaTime()`, using the exact same kernel monotonic clock:
    - `probe_init` (`bundle_id`, `process`, `wall_time`, `media_time`, `idle_gap_sec`)
    - `window_start` (`window_id`, `media_time`, `reason`)
    - `signal_change` (`window_id`, `media_time`, `category`, `active` — tracks per-category handoffs across `touch`, `gesture`, `uiview_anim`, `ca_anim`, `ca_action`, `scroll`)
    - `window_end` (`window_id`, `start_media_time`, `end_media_time`, `close_media_time`, `duration_sec`, `tick_count`, `reasons`, `max_touches`, `max_gestures`, `max_scrolls`)
  - **Mutually exclusive probe injection (`--probe-mode`)**:
    - `xcuitest` (default whenever command does not directly invoke `simctl launch`): exports unified `AUTO_REFINE_*` and `TEST_RUNNER_AUTO_REFINE_*` only; never exports `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` or `TEST_RUNNER_DYLD_INSERT_LIBRARIES`.
    - `direct`: exports `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` and `SIMCTL_CHILD_AUTO_REFINE_*` solely for direct `simctl launch --terminate-running-process` invocations.
  - **macOS (`record_macos_probe.py`, `AutoRefineMacRecorder.m`, & `AutoRefineMacContinuityProbe.m`)**: strictly native-only via the signed standalone `.app` bundle (`/Applications/AutoRefineMacRecorder.app`, `native-sck`, `SCStream` + `AVAssetWriter`, `target_fps: 60`) on the shared `CLOCK_UPTIME_RAW` domain:
    - Built and installed by `build_macos_probe.py --target recorder`, requiring an Apple Developer signing identity via `AUTO_REFINE_MAC_SIGN_IDENTITY` / `--sign-identity` (ad-hoc `-` is strictly prohibited for both debug and release builds so TCC grants persist across rebuilds under the same `CFBundleIdentifier` / `AUTO_REFINE_MAC_RECORDER_BUNDLE_ID`, with optional notarization/stapling via `AUTO_REFINE_MAC_NOTARY_PROFILE` / `--notary-profile` and custom install path via `AUTO_REFINE_MAC_RECORDER_APP`).
    - Launched via LaunchServices (`open -n -g`) so TCC attributes Screen Recording to `AutoRefineMacRecorder.app` rather than the caller shell; preflight (`--check-permission <tmp_file>`) queries `CGPreflightScreenCaptureAccess()` from the `.app` itself and fails immediately with `RuntimeError` if permission is missing (zero fallbacks and zero direct TCC database writes).
    - Performs a bounded startup handshake (`--startup-timeout-sec`, default `15.0s`) over a short-path `AF_UNIX` `SOCK_STREAM` control socket (`/tmp/ar-rec-...sock`) reading exact Frame-0 `CMSampleBufferGetPresentationTimeStamp` (`CMClockGetHostTimeClock()` == `CLOCK_UPTIME_RAW`, `{"event":"recording_started","frame0_media_time":T2,...}`) so `T1 <= T2 <= T3`.
    - Enforces clean control-socket `stop` -> `recording_stopped` finalization (with automatic stop on socket `EOF` to prevent orphaned background recorders), non-empty `video.mp4`, and valid `probe_init` in `AUTO_REFINE_PROBE_LOG` whenever probe instrumentation is active before writing `recording_meta.json`.
    - Inside the AppKit target, `AutoRefineMacContinuityProbe.m` tracks active intervals on `CACurrentMediaTime()` across `mouse` (clicks/drags), `keyboard` (key down/up, shortcuts, typing bursts, key repeats), `gesture` (trackpad & `NSGestureRecognizer`), `scroll` (`NSEventTypeScrollWheel` / live `NSScrollView` scroll & momentum), `appkit_anim` (`NSAnimation` / `NSViewAnimation`), `ca_anim` (`CALayer`), `ca_action` (`CAAction`), `window` (`NSWindow` resize/sheet/fullscreen & `NSPopover`), and `metal_draw`, while filtering out passive hover/cursor moves, blinking `NSTextInsertionIndicator` carets, and indeterminate spinners. Joystick / game-controller events (`GCController` / HID gamepad) are **TBD**.

## 3. macOS Host-Compile -> VM-Stage -> VM-Capture -> Host-Extract Topology

When targeting macOS AppKit apps with an isolated `pilot-macos27` relay VM:

1. **Compile on Host:** Build the target `.app` in the host worktree (`xcodebuild ... build`), build/cache `AutoRefineMacContinuityProbe.dylib` via `python3 build_macos_probe.py --sdk macosx --arch arm64`, and build/sign/notarize `AutoRefineMacRecorder.app` via `AUTO_REFINE_MAC_SIGN_IDENTITY=... AUTO_REFINE_MAC_NOTARY_PROFILE=... python3 build_macos_probe.py --target recorder`.
2. **Stage into VM:** Copy `/Applications/AutoRefineMacRecorder.app`, the target `.app`, `AutoRefineMacContinuityProbe.dylib`, `record_macos_probe.py`, and `record_ios_probe.py` into the acquired `pilot-macos27` guest via `relay-operator`.
3. **Capture inside VM:** Ensure Screen Recording permission is granted to `/Applications/AutoRefineMacRecorder.app` (pre-baked via GUI System Settings in the VM image or manually in System Settings > Privacy & Security > Screen & System Audio Recording), then run `record_macos_probe.py record-case` (native `AutoRefineMacRecorder.app`; pass `--probe-mode harness` for driver scripts launching the `.app` with `DYLD_INSERT_LIBRARIES` + `AUTO_REFINE_PROBE_LOG`), producing `run-<N>/run_manifest.json` and `cases/<case_id>/`.
4. **Extract & Audit on Host:** Pull `run-<N>/` back to the host repository under `.auto-refine/runs/<session_id>/`, run `prepare_audit_jobs.py` (optionally `--curate`), and fan out blind `visual-auditor` jobs locally.

## 4. Fixed-FPS 0-Based Time Grid & Lifecycle Sampling

`prepare_audit_jobs.py` maps each window `[start_media_time, end_media_time]` to
video time (`target_pts = probe_media_time - record_start_media_time`) and places
decoded I/P/B frames (`ffprobe` `frame=pts_time,pict_type`, never
`best_effort_timestamp_time`, zero `-r` time resampling) onto a unified 0-based
fixed-FPS time grid (`frame_00000.png` at `t = 0.0`, `t_n = n / target_fps`):

- **Mandatory `target_fps` in `recording_meta.json`**: every case MUST record a
  positive numeric `"target_fps"` (e.g. `60` from `record_ios_probe.py`); missing
  or non-positive `target_fps` raises `ValueError` immediately with no fallback to
  container `r_frame_rate`.
- **0-based grid mapping (`floor` / `ceil`)**:
  - Time-to-grid index: `n = floor(max(0, t) * target_fps + 1e-6)`.
  - Window start: `n_start = min(max_grid_n, floor(max(0, target_start_pts) * target_fps + 1e-6))`.
  - Window end: `n_end = min(max_grid_n, max(n_start, ceil(max(0, target_end_pts) * target_fps - 1e-6)))`.
  - Coded frame lookup at slot `n`: latest decoded frame with `pts_sec <= (n / target_fps) + 1e-6`, normalizing sub-tick VFR jitter onto `frame_<n:05d>.png`.
- **VFR hold expansion via POSIX hard links**: only the needed coded range
  `[min_coded .. max_coded]` is decoded once via passthrough extraction; repeated
  grid slots share the underlying regular file via POSIX hard links (`os.link`,
  falling back to `shutil.copy2` on `OSError`, never symlinks or Finder aliases)
  with zero extra disk bytes.
- **Lifecycle-bounded settled sampling (`visual/`)**: excludes pre-render launch
  blanks (`<= probe_init + 0.4s`) and post-teardown SpringBoard frames, sampling
  the settled initial screen before `window_1`, inter-window idle gap midpoints
  (`>= 0.20s`), and the final settled frame at the last `window_end`, using the
  same unified 0-based `target_fps` grid numbering `frame_<n:05d>.png`.

## 5. Workload-Aware Job Packing

`prepare_audit_jobs.py` packs extracted slices into `audit_plan.json`:

- Normal `0.3s–0.7s` animations (`18–42` frames) and scroll sequences stay
  unbroken inside one auditor job.
- Heavy continuity windows (`>= 40` frames by default) each receive a dedicated
  `visual-auditor` job.
- Lighter items pack via First-Fit Decreasing up to `--target-frames-per-job 80`
  and `--max-cases-per-job 10`.
- Only extreme continuous windows above `--hard-max-frames-per-window 120` split
  into consecutive segments with a `2`-frame overlap at every boundary.
