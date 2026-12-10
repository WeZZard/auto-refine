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

## Input Event Contract

Drive the target only with simulated hardware events, so every interaction
travels the app's real event path (`-[NSApplication sendEvent:]` on macOS,
the touch pipeline on iOS, trusted DOM events in browsers):

- **Pointer:** move the cursor and click, drag, or scroll at screen
  coordinates. On macOS, use `cua-driver` `click` / `drag` / `scroll` with
  `x`, `y` (pixel path), never `element_index` or `element_token`. On iOS and
  iPadOS, use XCUITest coordinate taps or gestures. In browsers, use
  Playwright `page.mouse` or `locator.click()`.
- **Keys:** send key events (`cua-driver` `press_key` / `hotkey`, XCUITest
  `typeKey`, Playwright `page.keyboard`).
- **Typing text** is the only exception. Typing may use accessibility value
  setting (`type_text`, `set_value`) when a key-by-key event stream is not the
  behaviour under test.
- **Never** use accessibility actions (`AXPress`, `AXShowMenu`, `AXPick`,
  `AXConfirm`, `AXCancel`, `AXOpen`) or direct state entry to stand in for a
  pointer or key interaction. A launch scenario may set the starting state,
  but the interaction under test must be performed with hardware events.
- **Record every input** in `cases/<case_id>/input_events.jsonl`, one line per
  input: `t` (`CLOCK_UPTIME_RAW` seconds), `kind` (`pointer`, `key`, `text`),
  `path` (`hardware` or `accessibility`), the target description, and the
  driver's raw result.
- **Verify delivery.** Run pointer and key cases with the probe attached. Each
  `hardware` input must have a matching `mouse` or `keyboard` interval in
  `probe.jsonl`. When one is missing, the event never reached the app.
- **Fail closed.** When hardware events cannot reach the target (for example,
  a guest without an Accessibility-trusted input injector), mark the case
  `failed` with reason `hardware_input_unavailable` in `test.log` and
  `run_manifest.json`. Do not fall back to accessibility actions; report the
  gap to the caller.

## Workflow

1. **Initialize or Reuse Run Directory & Verify Target Readiness**
   - When executing on an external worker, verify both the required platform
     capabilities (`xcode`, `simctl`, `ci-idle` for `ios`/`ipados`; `virtual`,
     `xcode`, `cua-driver`, `ci-idle` for `macos`) and whole-host
     `isolation: "exclusive"` were granted (wait `retryAfterSeconds` on
     `CAPACITY_BUSY`; fall back to the local `test` queue on
     `CAPABILITY_UNAVAILABLE` or unisolated providers), stage
     sources cleanly via `stage_workspace.py pack` / `unpack`, and confirm
     `record_ios_probe.py doctor` (`ios`/`ipados`) or
     `record_macos_probe.py doctor` (`macos`) exits `0` before recording.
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
     ```
     Note: `ui-capture` NEVER downloads, compiles, installs, or requests permissions
     for `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app`. That
     pre-flight belongs to `auto-refine` Step 2 (`doctor` / `install-recorder` /
     `request-permission` and `references/macos-vm-setup.md`).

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
   - **macOS AppKit runs** (isolated capture strictly assuming `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app` is already installed and authorized per `doctor` / `references/macos-vm-setup.md`): invoke `record_macos_probe.py record-case`, which launches the signed `AutoRefineMacRecorder.app` bundle via LaunchServices (`open -n -g`, never ad-hoc or direct child process) over an `AF_UNIX` control socket, checks Screen Recording permission non-interactively (`--check-permission`), captures native `ScreenCaptureKit` at 60 fps with exact Frame-0 `CMSampleBufferGetPresentationTimeStamp` / `CLOCK_UPTIME_RAW` handshake (`--startup-timeout-sec`) and mandatory `probe_init` verification, and injects `AutoRefineMacContinuityProbe.dylib`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py record-case \
       --run-dir "$run_dir" \
       --case-id "<case_id>" \
       --probe-mode direct \
       --auto-build-probe \
       -- <test_command...>
     ```
     Pass `--probe-mode harness` when `<test_command...>` is a Python/UI driver script that spawns the `.app` with `DYLD_INSERT_LIBRARIES=$AUTO_REFINE_PROBE_DYLIB` and `AUTO_REFINE_PROBE_LOG`.
     - **Keyboard ergonomics (`macos`):** When the bound exploration path tests macOS keyboard ergonomics or focus traversal, drive the app with `cua-driver` `hotkey` / `press_key` actions—exercising `Cmd+W`, `Cmd+,`, `Esc`, `Tab` / `Shift+Tab`, `Return`, `Space`, and arrow keys (`Up`/`Down`/`Left`/`Right`)—so `AutoRefineMacContinuityProbe` records `key` events in `probe.jsonl` alongside the synchronized frames.
     - **Relay extraction contract (`mcp-relay v0.23+`)**: Prefer declaring `run-<N>` directly as a directory extraction on `relay_acquire` rather than wrapping it in a tarball. `mcp-relay v0.23+` writes declared outputs under `extractions/<YYYYMMDDTHHMMSSZ>-<seq>/<relative-path>` preserving original filenames, reuses unchanged prior extractions on `relay_finish`, and returns every delivered entry in `relay_finish.extractions` with its exact host `destination` path.
   - **Other platforms** (e.g., Web via Playwright/OBS): write the same `cases/<case_id>/` files (`video.mp4`, `recording_meta.json`, `test.log`, and optional `probe.jsonl`) and register them in `run_manifest.json`.

4. **Slice Remotely (When Offloaded) & Return Compact Handoff**
   - When running inside a verified `exclusive` external worker, run
     `prepare_audit_jobs.py --run-dir "$run_dir"` inside the guest so the host
     only runs `prepare_audit_jobs.py --rebase-only --run-dir "$host_run_dir"`
     after extraction (bypassing the host's local `test` queue).
   - Report ONLY `session_id`, `run_index`, `run_dir`, `run_manifest.json` path, every delivered extraction's exact host `destination` path returned by `relay_finish` (when running via `relay-operator`, never omit `destination` or leave the parent agent to guess paths with `find -name`), recorded `case_id` list, and pass/fail exit codes to the parent agent. Keep noisy build/xcodebuild logs in `test.log`.
