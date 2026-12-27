# UI Capture Contract & Probe Frame Alignment

## 1. Session & Run Directory Layout

Each `(task-name, product-name, platform)` tuple runs in its own isolated `auto-refine` instance and stores artifacts under:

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
- Multiple platforms for the same product (e.g., `ios`, `ipados`, `macos`) MUST run in separate agent instances with separate session directories.

## 2. Synchronized Clock & Probe Events

Keep the bundled `probes/` directory together when copying the native sources. The iOS and macOS probes import shared headers from its root. Editing either header triggers a rebuild on the next probe build. A standalone custom source can still be built on its own.

- **Non-destructive preflight, authoritative manifest store, and normalized `case_id` identity**:
  - Both `autorefine.py capture ios record-case` and `autorefine.py capture macos record-case` complete non-destructive preflight validation—including rejecting empty or missing explicit `--probe-dylib` paths as well as verifying automatic probe compilation—before clearing prior `cases/<case_id>/` artifacts.
  - All writes and reads of `run_manifest.json` flow through `RunManifestStore`, which normalizes `case_id` values (preserving numeric `0` as `"0"`), replaces duplicate canonical entries with a fresh monotonic `capture_generation`, clears stale verification flags on re-recording, preserves integrity failures monotonically within the same capture, and rejects fractional, non-finite, or duplicate manifest entries fail-closed.
- **Single monotonic clock (`CLOCK_UPTIME_RAW` / `CACurrentMediaTime()`)**:
  - **iOS / iPadOS (`autorefine.py capture ios`)**: verifies `simctl bootstatus <udid> -b`, performs strict startup handshake waiting for `xcrun simctl io <udid> recordVideo` to print `"Recording started"` (`t_request_media_time <= record_start_media_time` via `time.clock_gettime(time.CLOCK_UPTIME_RAW)`), validates teardown exit status/stderr (`Invalid connection UUID`, etc.) and non-empty video + valid app-scoped `probe_init` (`bundle_id` present; non-app CLI tools skipped), and defers writing `recording_meta.json` until all checks pass. Inside the iOS target, `AutoRefineContinuityProbe.m` logs all events with `media_time = CACurrentMediaTime()`, using the exact same kernel monotonic clock:
    - `probe_init` (`bundle_id`, `process`, `wall_time`, `media_time`, `idle_gap_sec`)
    - `window_start` (`window_id`, `media_time`, `reason`)
    - `signal_change` (`window_id`, `media_time`, `category`, `active` — tracks per-category handoffs across `touch`, `gesture`, `uiview_anim`, `ca_anim`, `ca_action`, `scroll`)
    - `window_end` (`window_id`, `start_media_time`, `end_media_time`, `close_media_time`, `duration_sec`, `tick_count`, `reasons`, `max_touches`, `max_gestures`, `max_scrolls`)
  - **Mutually exclusive probe injection (`--probe-mode`)**:
    - `xcuitest` (default whenever command does not directly invoke `simctl launch`): exports unified `AUTO_REFINE_*` and `TEST_RUNNER_AUTO_REFINE_*` only; never exports `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` or `TEST_RUNNER_DYLD_INSERT_LIBRARIES`.
    - `direct`: exports `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` and `SIMCTL_CHILD_AUTO_REFINE_*` solely for direct `simctl launch --terminate-running-process` invocations.
  - **macOS (`autorefine.py capture macos`, `AutoRefineMacRecorder.m`, & `AutoRefineMacContinuityProbe.m`)**: strictly native-only via the signed standalone `.app` bundle (`~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app`, `native-sck`, `SCStream` + `AVAssetWriter`, `target_fps: 60`) on the shared `CLOCK_UPTIME_RAW` domain:
    - Built/packaged by `autorefine.py capture build-macos-probe --target recorder` (`AUTO_REFINE_MAC_SIGN_IDENTITY`, optional `AUTO_REFINE_MAC_NOTARY_PROFILE`, `--package-dir`), or installed from signed GitHub Releases / local archive via `autorefine.py capture macos install-recorder` (unconditionally clearing `com.apple.quarantine` and validating non-`cdhash` `codesign` requirements; optional `--remove-legacy-applications` cleans `/Applications/AutoRefineMacRecorder.app`).
    - Pre-run readiness checked via strictly read-only `autorefine.py capture macos doctor` (`--require-release-signature` for distributed builds), verifying path, zero legacy `/Applications/` duplicate, signature, `ffmpeg`/`ffprobe`, unlocked Aqua GUI session, `--check-permission`, and live 1-frame `--smoke-frame` capture (catching 30-day `ScreenCaptureApprovals` consent prompts). Initial interactive registration uses `request-permission` (`--request-permission`); VM/physical-host preparation follows `references/macos-vm-setup.md`.
    - During test runs, launched strictly non-interactively via LaunchServices (`open -n -g`) over `/tmp/ar-rec-...sock` reading exact Frame-0 `CMSampleBufferGetPresentationTimeStamp` (`CMClockGetHostTimeClock()` == `CLOCK_UPTIME_RAW`, `{"event":"recording_started","frame0_media_time":T2,...}`) so `T1 <= T2 <= T3`.
    - Enforces clean control-socket `stop` -> `recording_stopped` finalization (with automatic stop on socket `EOF`), non-empty `video.mp4`, and valid `probe_init` in `AUTO_REFINE_PROBE_LOG` before writing `recording_meta.json` (zero fallbacks and zero `TCC.db` writes).
    - Inside the AppKit target, `AutoRefineMacContinuityProbe.m` tracks active intervals on `CACurrentMediaTime()` across `mouse` (clicks/drags), `keyboard` (key down/up, shortcuts, typing bursts, key repeats), `gesture` (trackpad & `NSGestureRecognizer`), `scroll` (`NSEventTypeScrollWheel` / live `NSScrollView` scroll & momentum), `appkit_anim` (`NSAnimation` / `NSViewAnimation`), `ca_anim` (`CALayer`), `ca_action` (`CAAction`), `window` (`NSWindow` resize/sheet/fullscreen & `NSPopover`), and `metal_draw`, while filtering out passive hover/cursor moves, blinking `NSTextInsertionIndicator` carets, and indeterminate spinners. Joystick / game-controller events (`GCController` / HID gamepad) are **TBD**.

## 3. Capability- & Exclusivity-Gated External Offload (`macos`, `ios`, `ipados`)

Do not assume test execution must run on the local control machine. Discover external execution capabilities openly from the session's available tools (MCP servers, subagents, skills, or machine-local configuration) against a strict **capabilities + whole-host exclusivity** gate (without hardcoding any single provider inside Python scripts):

- **Platform capability requests:**
  - **`ios` / `ipados` Simulator:** `require: ["xcode", "simctl", "ci-idle"]` with `isolation: "exclusive"` (supports scarcity-aware placement across `durable` Macs and `virtual` macOS VMs; verified via read-only `autorefine.py capture ios doctor --platform <ios|ipados>`).
  - **`macos` AppKit:** pre-authorized `virtual` image (or `require: ["virtual", "xcode", "cua-driver", "ci-idle"]`) with `isolation: "exclusive"` (verified via read-only `autorefine.py capture macos doctor`).
- **Whole-host resource isolation veto:** An external capability is eligible ONLY when it guarantees whole-host `isolation: "exclusive"` (locking the entire remote worker host, excluding the local `control` host, and enforcing live telemetry checks such as `cpu_busy_pct < 35%`, healthy memory/thermal state, and `ci-idle`). If no external tool is available, if an external tool cannot guarantee whole-host resource isolation (such as an unisolated shared SSH host or a local single-host VM sharing the local CPU), or if the provider returns `CAPABILITY_UNAVAILABLE` (`retryable: false`), fall back immediately to local execution serialized through the built-in `test` queue (`./references/work-queue.md`).
- **Non-blocking wait on `CAPACITY_BUSY`:** When an external exclusive provider offers the required capabilities but all eligible workers are currently occupied (`CAPACITY_BUSY`, `retryable: true`, `retryAfterSeconds`), enter a non-blocking wait for `retryAfterSeconds` and retry rather than spinning or overloading the local control host.

When offloading full test-time execution to a verified exclusive external worker (or an `isolated-vm` prepared per `references/macos-vm-setup.md`):

1. **Pack Symlink-Safe Source Workspace on Host:** Bundle the target worktree (excluding `.git/`, `.auto-refine/`, `DerivedData/`, `.build/`, and `__pycache__/`, materializing intra-repo symlinks as regular files) together with the skill runtime via:
   ```bash
   python3 <SCRIPT_PREFIX>/autorefine.py capture pack \
     --repo <worktree_root> --out <archive.tar.gz> --include-skill-root <skill_root>
   ```
   (For legacy host-compile macOS VMs, pre-building the `.app` and `AutoRefineMacContinuityProbe.dylib` on the host remains supported when explicitly needed, but full remote build + capture + slicing keeps host CPU free.)
2. **Stage into Exclusive Worker & Run Read-Only Preflight:** Transfer the archive into the acquired exclusive guest, unpack safely with `autorefine.py capture unpack --archive <archive.tar.gz> --dest <guest_work>`, and confirm `autorefine.py capture ios doctor` (`ios`/`ipados`) or `autorefine.py capture macos doctor` (`macos`) exits `0` (checking `host_id` differs from local `autorefine.py work-queue host-id`).
3. **Compile, Capture, Slice, and Test Inside the Exclusive Worker:** Execute probe build (`autorefine.py capture build-ios-probe` or `autorefine.py capture build-macos-probe`), target app/test build, `autorefine.py capture ios record-case` or `autorefine.py capture macos record-case` (pass `--probe-mode harness` for macOS driver scripts launching the `.app` with `DYLD_INSERT_LIBRARIES` + `AUTO_REFINE_PROBE_LOG`), and `autorefine.py capture slice --run-dir "$guest_run_dir"` inside the remote worker (keeping the warm lease across a wave for fast incremental builds and running wave `full_test_command` inside the same exclusive worker). Because execution occurs on the remote exclusive worker, it bypasses the host's local `test` queue completely.
4. **Extract, Rebase Paths (`< 10 ms`), and Audit on Host:** Pull `run-<N>/` back to the host repository under `.auto-refine/runs/<session_id>/` (when using `mcp-relay v0.23+`, declare `run-<N>` directly as a directory extraction on `relay_acquire` rather than tarring, and copy from the exact host `extractions[].destination` path returned by `relay_finish` under `extractions/<YYYYMMDDTHHMMSSZ>-<seq>/<relative-path>`—never blindly search `relay-evidence/` with `find -name`; if unpacking any archive on the host, always use `set -euo pipefail`, verify `test -f "$ARCHIVE"` before invoking `tar`/`bsdtar`, and redirect stdin `</dev/null` so an empty path cannot stall on PTY stdin). Run `python3 <SCRIPT_PREFIX>/autorefine.py capture slice --rebase-only --run-dir "$host_run_dir"` (zero `ffmpeg`, unqueued, verifying every sliced PNG exists on disk), and fan out blind `visual-auditor` jobs locally.

## 4. Fixed-FPS 0-Based Time Grid & Lifecycle Sampling

`autorefine.py capture slice` maps each window `[start_media_time, end_media_time]` to video time (`target_pts = probe_media_time - record_start_media_time`) and places decoded I/P/B frames (`ffprobe` `frame=pts_time,pict_type`, never `best_effort_timestamp_time`, zero `-r` time resampling) onto a unified 0-based fixed-FPS time grid (`frame_00000.png` at `t = 0.0`, `t_n = n / target_fps`):

- **Mandatory `target_fps` in `recording_meta.json`**: every case MUST record a positive numeric `"target_fps"` (e.g. `60` from `autorefine.py capture ios`); missing or non-positive `target_fps` raises `ValueError` immediately with no fallback to container `r_frame_rate`.
- **0-based grid mapping (`floor` / `ceil`)**:
  - Time-to-grid index: `n = floor(max(0, t) * target_fps + 1e-6)`.
  - Window start: `n_start = min(max_grid_n, floor(max(0, target_start_pts) * target_fps + 1e-6))`.
  - Window end: `n_end = min(max_grid_n, max(n_start, ceil(max(0, target_end_pts) * target_fps - 1e-6)))`.
  - Coded frame lookup at slot `n`: latest decoded frame with `pts_sec <= (n / target_fps) + 1e-6`, normalizing sub-tick VFR jitter onto `frame_<n:05d>.png`.
- **VFR hold expansion via POSIX hard links**: only the needed coded range `[min_coded .. max_coded]` is decoded once via passthrough extraction; repeated grid slots share the underlying regular file via POSIX hard links (`os.link`, falling back to `shutil.copy2` on `OSError`, never symlinks or Finder aliases) with zero extra disk bytes.
- **Lifecycle-bounded settled sampling (`visual/`)**: excludes pre-render launch blanks (`<= probe_init + 0.4s`) and post-teardown SpringBoard frames, sampling the settled initial screen before `window_1`, inter-window idle gap midpoints (`>= 0.20s`), and the final settled frame at the last `window_end`, using the same unified 0-based `target_fps` grid numbering `frame_<n:05d>.png`.

## 5. Workload-Aware Job Packing

`autorefine.py capture slice` packs extracted slices into `audit_plan.json`:

- Normal `0.3s–0.7s` animations (`18–42` frames) and scroll sequences stay unbroken inside one auditor job.
- Heavy continuity windows (`>= 40` frames by default) each receive a dedicated `visual-auditor` job.
- Lighter items pack via First-Fit Decreasing up to `--target-frames-per-job 80` and `--max-cases-per-job 10`.
- Only extreme continuous windows above `--hard-max-frames-per-window 120` split into consecutive segments with a `2`-frame overlap at every boundary.
