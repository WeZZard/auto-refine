---
name: ui-capture
description: >-
  Execute UI tests or interactive playtest runs with synchronized screen
  recording and runtime animation/gesture instrumentation, writing standardized
  artifacts to `.auto-refine/runs/<session_id>/run-<N>/` for isolated context
  execution (local subagents or remote relay guests).
---

# UI Capture

Execute UI test suites or scripted playtest commands in an isolated execution
context, attach platform animation and gesture instrumentation when available,
and write standardized capture artifacts to disk without returning bulky build
logs or raw frame dumps to the orchestrator.

Resolve `SKILL_SCRIPTS` via Claude Code's plugin root (`SKILL_SCRIPTS="${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

## On-Disk Output Contract

Every capture run MUST populate `.auto-refine/runs/<session_id>/run-<N>/`:

- `<session_id>`: `<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>`
  (lowercase ASCII slugs, explicit `Z` or `+HHMM`/`-HHMM` timezone offset).
- `<run-N>`: `run-1`, `run-2`, ... inside the session directory.
- Required outputs per `run-<N>/`:
  - `run_manifest.json` (`session_id`, `run_index`, `platform`, `device`, `cases[]`)
  - `cases/<case_id>/video.mp4`
  - `cases/<case_id>/recording_meta.json` (`record_start_media_time`, `clock_domain`, `video_file`)
  - `cases/<case_id>/test.log`
  - `cases/<case_id>/probe.jsonl` (produced whenever instrumentation is attached)

## Workflow

1. **Initialize or Reuse Run Directory**
   - When the caller passes an existing `--run-dir` or `--session-dir`, use it directly.
   - Otherwise allocate the next `run-<N>` directory cleanly:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_ios_probe.py init-session \
       --runs-root .auto-refine/runs \
       --task "<task-name>" \
       --product "<product-name>" \
       --platform "<platform>" \
       --tz "UTC"
     ```

2. **Build Probe Instrumentation (iOS / iPadOS or macOS)**
   - For iOS/iPadOS Simulator or device targets:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/build_ios_probe.py --sdk iphonesimulator --arch arm64
     ```
   - For macOS AppKit targets (`mouse`, `keyboard`, `gesture`, `scroll`, `appkit_anim`, `ca_anim`, `window`, `metal_draw`; joystick/gamepad events are TBD):
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/build_macos_probe.py --sdk macosx --arch arm64
     # Build & install signed /Applications/AutoRefineMacRecorder.app once per developer identity:
     AUTO_REFINE_MAC_SIGN_IDENTITY="<Developer Signing Identity>" \
       python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/build_macos_probe.py --target recorder --sdk macosx --arch arm64
     ```

3. **Run Test Command with Synchronized Recording & Instrumentation**
   - **iOS / iPadOS Simulator runs**: invoke `record_ios_probe.py record-case`, which verifies `xcrun simctl bootstatus <udid> -b`, performs strict startup handshake on `simctl recordVideo`'s `"Recording started"` (`CLOCK_UPTIME_RAW`), checks teardown exit code + stderr, and enforces `probe_init` presence before writing `recording_meta.json`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_ios_probe.py record-case \
       --run-dir "$run_dir" \
       --case-id "<case_id>" \
       --udid "<udid>" \
       --probe-mode auto \
       --auto-build-probe \
       -- <test_command...>
     ```
     - All probe environment variables MUST use the unified `AUTO_REFINE_*` prefix (never `AUTOREFINE_*`).
     - In `xcuitest` mode (default whenever `<test_command...>` does not directly invoke `simctl launch`), `record_ios_probe.py` exports `AUTO_REFINE_*` and `TEST_RUNNER_AUTO_REFINE_*` and NEVER exports `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` or `TEST_RUNNER_DYLD_INSERT_LIBRARIES`. Forward them inside `XCTestCase` via:
       ```swift
       let env = ProcessInfo.processInfo.environment
       if let dylib = env["AUTO_REFINE_PROBE_DYLIB"], !dylib.isEmpty {
           app.launchEnvironment["DYLD_INSERT_LIBRARIES"] = dylib
       }
       for key in ["AUTO_REFINE_PROBE_LOG", "AUTO_REFINE_PROBE_IDLE_GAP_MS", "AUTO_REFINE_PROBE_VERBOSE_TICKS"] {
           if let val = env[key], !val.isEmpty { app.launchEnvironment[key] = val }
       }
       ```
     - Only direct `simctl launch --terminate-running-process` invocations use `--probe-mode direct` (`SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` + `SIMCTL_CHILD_AUTO_REFINE_PROBE_LOG`).
   - **macOS AppKit runs** (recommended topology: compile target `.app` and probe on host, stage signed `/Applications/AutoRefineMacRecorder.app` + artifacts into `pilot-macos27` VM via `relay-operator`, run & record inside VM, and extract `run-<N>/` back to host): invoke `record_macos_probe.py record-case`, which launches the signed `AutoRefineMacRecorder.app` bundle via LaunchServices (`open -n -g`, never ad-hoc or direct child process) over an `AF_UNIX` control socket, checks Screen Recording permission from the `.app` itself (`--check-permission`), captures native `ScreenCaptureKit` at 60 fps with exact Frame-0 `CMSampleBufferGetPresentationTimeStamp` / `CLOCK_UPTIME_RAW` handshake (`--startup-timeout-sec`) and mandatory `probe_init` verification, and injects `AutoRefineMacContinuityProbe.dylib`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py record-case \
       --run-dir "$run_dir" \
       --case-id "<case_id>" \
       --probe-mode direct \
       --auto-build-probe \
       -- <test_command...>
     ```
     Pass `--probe-mode harness` when `<test_command...>` is a Python/UI driver script that spawns the `.app` with `DYLD_INSERT_LIBRARIES=$AUTO_REFINE_PROBE_DYLIB` and `AUTO_REFINE_PROBE_LOG`.
   - **Other platforms** (e.g., Web via Playwright/OBS): write the same `cases/<case_id>/` files (`video.mp4`, `recording_meta.json`, `test.log`, and optional `probe.jsonl`) and register them in `run_manifest.json`.

4. **Return Compact Handoff**
   - Report ONLY `session_id`, `run_index`, `run_dir`, `run_manifest.json` path, recorded `case_id` list, and pass/fail exit codes to the parent agent. Keep noisy build/xcodebuild logs in `test.log`.
