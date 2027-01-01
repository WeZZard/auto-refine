---
name: ui-capture
description: >-
  Exercise a source or destination with real input during behavior discovery and interaction testing, including automated UI tests. Adapt to the live interface, capture transitions and delayed responses, and return verified evidence. Capture synchronized video for app runs and collect runtime probe data when instrumented.
---

# UI Capture

Use the absolute path of the `scripts/` directory beside the `SKILL.md` Pi loaded for `ui-capture` as `$SKILL_SCRIPTS`. Keep `.auto-refine/` paths relative to the target repository root. If Pi's shell resolves `python3` to an older version, use the Python 3.15 interpreter explicitly.

If Pi has no subagent tool, run each delegated assignment in a fresh `pi --print --no-session` process. Apply the assignment's tool and context restrictions at launch.

Use `python3 "$SKILL_SCRIPTS/autorefine.py" --help` for the command groups in this skill. Append `--help` to any group or command, including `capture ios record-case` and `capture macos record-case`, for arguments and examples.

## Identify the phase

UI Capture supplies real input and evidence in two Auto Refine phases. Auto Refine owns the map, task assignments and judgments. Keep discovery, execution, blind observation and judging in separate contexts.

- **Discover Behaviors** runs on the prepared baseline once per refinement iteration. Explore many interactions in that pass. Return starting states, ordered actions, transitions, settled results, newly accessible controls and reproducible reset instructions. Preserve source evidence separately.
- **Observe Build Results** runs on a specific integrated destination build and again on every replacement. Use its supplied build ID, journey ID and ordered step positions to name fresh output directories. Restore Entry, replay the path and report failed preconditions or input before review. Never borrow frames from another build or occurrence. Drive shared UIs serially. Concurrent input requires separate, demonstrably independent focus, data, accounts, clipboard and services. Restore a mid-path checkpoint only when its state and history match replay and earlier evidence is still valid on this build.

Return verified evidence and input logs to the caller. Independent blind reviewers interpret the staged app frames.

## Prepare the capture

Identify the source or destination, launch configuration, starting state, environment, dataset and intended interaction from the request and session. Use the locked snapshot and local assets for a distinct source. Keep its evidence separate from destination recordings. When the destination is its own source, exercise it in place.

1. Follow the [execution host and queue rules](./references/execution-host.md). Acquire the required VM and GUI driver sessions. Close every resource and stop every recorder in a `finally` block, including on failure. Never hold a queue slot between commands.
2. For remote work, stage the working tree and this skill's scripts and probes with `capture pack` and `capture unpack`. In the guest, confirm a distinct host ID and check readiness with the platform's `doctor` where available. On failure, stop and return the exit code and diagnostics to preflight. Never install the recorder or request permission during capture.
3. Reuse the caller's session or start an isolated one under `.auto-refine/runs/`. For app runs, reuse the assigned run directory or allocate the next run with the platform's `init-session` where available. Keep each platform separate.
4. For interactive cases, use `capture ios record-case` for iOS and iPadOS apps in Simulator and `capture macos record-case` for macOS apps. Follow the [probe integration and timing guide](./references/continuity-probe.md) for these platforms. Pass `--app-bundle-id` from the selected build and either `--auto-build-probe` or `--probe-dylib`. Choose the probe mode by how the app launches. Keep the driver and test runner uninstrumented.

## Exercise the interaction

Inspect how any relevant UI test establishes the starting state and sends the action. Reuse it when the driver delivers real input and the run can capture the required evidence. If the test bypasses the interaction, reuse its setup and replay the action with a suitable driver. For example, when testing search as you type, send key events even if the test sets the query directly. If no test applies, drive the live interface from the requested starting state.

Reproduce the starting conditions and inspect the live interface. Locate the intended target, check focus and visibility, and choose the input and recording method that will show the response. Start capturing before the action. Follow the transition through any intermediate states and delayed updates. For example, after a drop, keep watching through the list reorder and the save response.

Drive the interface through the same event path a person would use. A launch fixture may set the initial state. Never use direct state changes or accessibility actions such as `AXPress`, `AXShowMenu`, `AXPick`, `AXConfirm`, `AXCancel` or `AXOpen` for the interaction under test.

- For macOS apps, pass the same `cua-driver` session on every call. Disable the agent cursor with `set_agent_cursor_enabled` before recording. Use desktop coordinates for hardware clicks, drags and scrolling. Never press via `element_token` or `element_index`. Synthesize gesture phases for trackpad actions.
- Exercise keyboard focus and shortcuts with real key events. Check Cmd+W, Cmd+comma, Escape, Tab and Shift+Tab, Return, Space and arrow keys where applicable.
- For iOS and iPadOS apps, send taps, swipes, presses, gestures and key events through XCUITest using `XCUIElement` or `XCUICoordinate`. Use Simulator controls or `XCUIDevice` for rotation, motion, device buttons, location and appearance.
- Accessibility value setting is allowed only for entering text when typing itself is outside the test. If the required input cannot be delivered, fail the case as `hardware_input_unavailable` and tell the caller.

## Choose a browser capture method

For web apps and HTML prototypes, use browser input logs and visual evidence without a continuity probe. Inspect the page and choose a method that fits the interaction. Use Playwright directly or another available browser driver for hover, drag, scrolling, touch, canvas changes or responses that depend on live timing. Adapt locators and gestures to the page as it changes. Wait for observable results, including pending work that finishes after the first visible response.

For a control inventory, static views or repeatable clicks and key presses, the bundled helper can replay a spec and sample finite Web Animations. Use `node "$SKILL_SCRIPTS/web_capture/html_capture.mjs" --help` for the spec and modes. Reserve `eval` for setup. Omit time caps for verification.

- For a locked HTML source, always pass `--session-dir "$session_dir"` to the helper. For live capture, open the URL it returns with `--print-locked-url --session-dir "$session_dir"`. Supply `--html` for another page inside the snapshot. Stop on a lock error.
- Treat inventory entries as leads. The helper samples animations it finds just after input by pausing and seeking them. An empty list can miss motion that starts later. Inspect the frames and `motion.json` for missing or truncated transitions. Use live capture when timing matters or the sample misses part of the response.
- For HTML prototype evidence, write each attempt under a fresh output directory in `<session_dir>/source/captures/`. Use `--out` for the helper. For each interaction, keep `input_events.jsonl`, ordered PNGs and `motion.json` with the frame filenames in `frames` under `<case_id>/<input_id>/`. Preserve this layout for live captures and distinguish elapsed times from sampled animation offsets.

## Verify and return evidence

Inspect the evidence against the live interaction. Check that it shows the intended target, starting state, transition and settled result. If the view is cropped, the input missed or the recording ends early, adjust the framing, input, timing or tool and try again. Distinguish a confirmed lack of response from a gap in capture. Report unresolved gaps to the caller.

- Log one JSON object per interaction in `input_events.jsonl` using the fields in `capture check-inputs --help`. Keep the raw driver result and mark setup events separately. For an instrumented case, check the recorded probe log against the app's identity and input timing. Return any mismatch to preflight and recapture after correcting the launch.
- For every app run, including web apps, provide synchronized video and `run_manifest.json` with the session ID, run index, platform, device and cases. Keep `video.mp4`, `recording_meta.json` and `test.log` under `cases/<case_id>/`. Metadata must include `record_start_media_time`, positive `target_fps`, `clock_domain` and `video_file`. Include `probe.jsonl` when instrumented.
- For app runs, verify device motion and shake on video and note them in the test log. Compare independent settled screenshots with the video using `capture check-stale`. Pass the run and case to both checks so they update the manifest. Treat stale or window-lost video as `capture_stale`.
- When offloading, run `capture slice` for recorded runs inside the guest. Retrieve the entire `run-<N>` or prototype capture directory. Request directory extraction when available. Use the exact destination reported by the provider. Never search for a similarly named run. For archives, verify that the archive exists and prevent the extractor from reading standard input. Leave the retrieved plan for the caller to rebase on the host.

Return the session ID, case IDs, exact local evidence or extraction paths, capture status, limitations and exit codes. For prototype frames, include input IDs, ordered session-relative frame paths and the input and timing logs. For app runs, include the run index, run directory and manifest path. Leave raw media and verbose logs on disk. The caller interprets the behavior and updates the exploration map.
