---
name: ui-capture
description: >-
  Execute UI tests or interactive playtest runs with synchronized screen recording and runtime animation/gesture instrumentation, writing standardized artifacts to `.auto-refine/runs/<session_id>/run-<N>/` for isolated context execution (local subagents or isolated remote/VM workers).
---

# UI Capture

Resolve `SKILL_SCRIPTS` via Claude Code's plugin root (`SKILL_SCRIPTS="${CLAUDE_PLUGIN_ROOT}/skills/ui-capture/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

Use `python3 "${CLAUDE_PLUGIN_ROOT}/skills/ui-capture/scripts/autorefine.py" --help` for the command groups in this skill. Append `--help` to any group or command, including `capture ios record-case` and `capture macos record-case`, for arguments and examples. For the HTML capture spec use `node "${CLAUDE_PLUGIN_ROOT}/skills/ui-capture/scripts/web_capture/html_capture.mjs" --help`.

## Own the capture from acquisition to cleanup

1. Follow the [execution host and queue rules](./references/execution-host.md). Acquire the required VM and GUI driver sessions. Close every resource and stop every recorder in a `finally` block, including on failure. Never hold a queue slot between commands.
2. For remote work, stage the working tree and this skill's scripts and probes with `capture pack` and `capture unpack`. In the guest, confirm a distinct host ID and run the platform's `doctor`. On a failed readiness check, stop and return the exit code and diagnostics to preflight. Never install the recorder or request permission during capture.
3. Reuse the caller's run directory. If only a session directory is available, allocate its next run with the platform's `init-session`. Otherwise start an isolated session under `.auto-refine/runs/`. Keep each platform separate.

## Record real input

Locate controls by any reliable means. Drive them through the same event path a person would use. A launch fixture may set the initial state. Never use direct state changes or accessibility actions such as `AXPress`, `AXShowMenu`, `AXPick`, `AXConfirm`, `AXCancel` or `AXOpen` for the interaction under test.

- On macOS, pass the same `cua-driver` session on every call. Disable the agent cursor with `set_agent_cursor_enabled` before recording. Use desktop coordinates for hardware clicks, drags and scrolling. Never press via `element_token` or `element_index`. Synthesize gesture phases for trackpad actions.
- Exercise keyboard focus and shortcuts with real key events. Check Cmd+W, Cmd+comma, Escape, Tab and Shift+Tab, Return, Space and arrow keys where applicable.
- On iOS and iPadOS, send taps, swipes, presses, gestures and key events through XCUITest using `XCUIElement` or `XCUICoordinate`. Use Simulator controls or `XCUIDevice` for rotation, motion, device buttons, location and appearance.
- In a browser, use Playwright mouse, locator and keyboard events. For a locked HTML source, supply the session directory to `html_capture.mjs`. Inventory the controls, capture settled states and sample finite animations through their full duration. Avoid optional time caps for verification.
- Accessibility value setting is allowed only for entering text when typing itself is outside the test. If the required input cannot be delivered, fail the case as `hardware_input_unavailable` and tell the caller.

## Save and verify evidence

- For native apps, follow the [probe integration and timing guide](./references/continuity-probe.md). Use the platform's `record-case` with instrumentation for interactive cases. Build with the bundled sources or supply an existing probe. Pick harness mode for a macOS driver that launches the app. Never inject into the XCUITest runner.
- Each native or web app run must have `run_manifest.json` with the session ID, run index, platform, device and cases. Keep `video.mp4`, `recording_meta.json` and `test.log` under `cases/<case_id>/`. Metadata must include `record_start_media_time`, positive `target_fps`, `clock_domain` and `video_file`. Include `probe.jsonl` when instrumented. Keep captures of a distinct source, including HTML prototypes, separate from destination recordings.
- Log one JSON object per interaction in `input_events.jsonl` using the fields in `capture check-inputs --help`. Keep the raw driver result and mark setup events separately. Run the check with the probe log when attached. Verify device motion and shake on video and note them in the test log. For each independent settled screenshot, use `capture check-stale` against the recorded video. Pass the run and case to both checks so they update the manifest. Treat stale or window-lost video as `capture_stale`. Return failures with their exit codes.
- When offloading, run `capture slice` inside the guest and retrieve the entire `run-<N>` directory. Request directory extraction when available. Use the exact destination reported by the provider. Never search for a similarly named run. For archives, verify that the archive exists and prevent the extractor from reading standard input. Leave the retrieved plan for the caller to rebase on the host.
- Return only the session ID, run index, run directory, manifest path, exact local extraction path, case IDs and pass or fail results with exit codes. Leave raw frames and verbose logs on disk.
