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
     ```

3. **Run Test Command with Synchronized Recording & Instrumentation**
   - **iOS / iPadOS Simulator runs**: invoke `record_ios_probe.py record-case`, which listens for `simctl recordVideo`'s `"Recording started"`, records `CLOCK_UPTIME_RAW`, injects `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` + `SIMCTL_CHILD_AUTO_REFINE_PROBE_LOG`, executes the command, and flushes `video.mp4` cleanly via `SIGINT`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_ios_probe.py record-case \
       --run-dir "$run_dir" \
       --case-id "<case_id>" \
       --udid "<udid>" \
       --auto-build-probe \
       -- <test_command...>
     ```
   - **macOS AppKit runs** (recommended topology: compile target `.app` and probe on host, stage into `pilot-macos27` VM via `relay-operator`, run & record inside VM, and extract `run-<N>/` back to host): invoke `record_macos_probe.py record-case`, which defaults to `--recorder auto` (`cua-driver` `ScreenCaptureKit` via `cua-driver mcp`, with local `/usr/sbin/screencapture -v` fallback), anchors `CLOCK_UPTIME_RAW`, and injects `AutoRefineMacContinuityProbe.dylib`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py record-case \
       --run-dir "$run_dir" \
       --case-id "<case_id>" \
       --recorder auto \
       --probe-mode direct \
       --auto-build-probe \
       -- <test_command...>
     ```
     Pass `--probe-mode harness` when `<test_command...>` is a Python/`cua-driver` driver script that spawns the `.app` with `DYLD_INSERT_LIBRARIES=$AUTO_REFINE_PROBE_DYLIB` and `AUTO_REFINE_PROBE_LOG`.
     - **Relay extraction contract (`mcp-relay v0.23+`)**: Prefer declaring `run-<N>` directly as a directory extraction on `relay_acquire` rather than wrapping it in a tarball. `mcp-relay v0.23+` writes declared outputs under `extractions/<YYYYMMDDTHHMMSSZ>-<seq>/<relative-path>` preserving original filenames, reuses unchanged prior extractions on `relay_finish`, and returns every delivered entry in `relay_finish.extractions` with its exact host `destination` path.
   - **Other platforms** (e.g., Web via Playwright/OBS): write the same `cases/<case_id>/` files (`video.mp4`, `recording_meta.json`, `test.log`, and optional `probe.jsonl`) and register them in `run_manifest.json`.

4. **Return Compact Handoff**
   - Report ONLY `session_id`, `run_index`, `run_dir`, `run_manifest.json` path, every delivered extraction's exact host `destination` path returned by `relay_finish` (when running via `relay-operator`, never omit `destination` or leave the parent agent to guess paths with `find -name`), recorded `case_id` list, and pass/fail exit codes to the parent agent. Keep noisy build/xcodebuild logs in `test.log`.
