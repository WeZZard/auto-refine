# Continuity probes for iOS, iPadOS and macOS apps

The driver sends input. The recorder captures what appears on screen. The continuity probe runs inside the app and timestamps input and motion. Compare all three to distinguish a missed interaction, an incomplete recording and a real motion defect. Keep the bundled `probes/` directory intact. The UIKit and AppKit probes share headers at its root.

## Attach the probe to the app

Get the app's bundle ID from the selected build's `CFBundleIdentifier` or its launch configuration, including any debug suffix. Pass it to `record-case` with `--app-bundle-id`. Keep the expected ID independent of the probe log. Choose the attachment mode by which process launches the app.

- **iOS and iPadOS Simulator.** Use `--probe-mode xcuitest` when XCUITest launches the app. For a direct `simctl launch --terminate-running-process`, use `--probe-mode direct`. A direct launch still needs an input driver for interactions.
- **macOS.** Use `--probe-mode direct` when the command is the app executable. When a driver launches the app, use `--probe-mode harness`. Have the driver set `DYLD_INSERT_LIBRARIES` on the child app using `AUTO_REFINE_PROBE_DYLIB` and forward `AUTO_REFINE_PROBE_LOG`. Keep the harness uninstrumented.

For XCUITest, forward the probe environment into the application before `app.launch()`. Keep the test runner free of injected libraries. Never set `TEST_RUNNER_DYLD_INSERT_LIBRARIES` or `SIMCTL_CHILD_DYLD_INSERT_LIBRARIES` on the XCUITest path.

```swift
let env = ProcessInfo.processInfo.environment
if let dylib = env["AUTO_REFINE_PROBE_DYLIB"], !dylib.isEmpty {
    app.launchEnvironment["DYLD_INSERT_LIBRARIES"] = dylib
}
for key in ["AUTO_REFINE_PROBE_LOG", "AUTO_REFINE_PROBE_IDLE_GAP_MS", "AUTO_REFINE_PROBE_VERBOSE_TICKS"] {
    if let value = env[key] { app.launchEnvironment[key] = value }
}
```

## Check the clock and event log

- Verify that `probe.jsonl` starts with one `probe_init` naming the expected `bundle_id` and a nonempty `process`. Record separate launches in separate cases because window IDs restart with the process. On `probe_identity_unverified`, check the target and forwarding, rebuild outdated probes and capture again. Never infer the app's identity from a test result.
- Pass the run and case to `capture check-inputs` to check the recorded probe automatically. For a standalone log, pass both `--probe-jsonl` and `--app-bundle-id`. Input verification and slicing use the saved `app_bundle_id` and `probe_process` in `recording_meta.json` for recorded cases.
- Use `CLOCK_UPTIME_RAW` seconds for driver events and `CACurrentMediaTime()` for probe events. Subtract `record_start_media_time` from a probe timestamp to locate it in the video. On Simulator the anchor is the recorder's startup acknowledgement. On macOS it is the first frame's presentation timestamp, between the request and acknowledgement.
- Match `window_start`, `signal_change` and `window_end` by `window_id`. A change in the active signal can hand off from touch or keyboard to scrolling or animation without ending a window. Use `start_media_time` and `end_media_time` for the interval. The later close time includes the idle gap.
- UIKit covers touches, gestures, scrolling, keyboard events and animations. AppKit also covers mouse input, window changes and Metal drawing. Passive hover, blinking carets and indeterminate spinners are poor evidence of user activity.
- Re-record a failed case. A later passing check on the same recording cannot erase an integrity failure. A fresh capture resets verification and needs new checks.

## Select and interpret frames

- A recorder may hold one coded frame across many display intervals. For variable frame rate video, use decoded frame timestamps (`frame=pts_time`) in presentation order. Packet order can differ when the codec uses B-frames. Avoid wall-clock resampling and frame numbers inferred from the nominal video rate.
- Each case needs a positive `target_fps` in `recording_meta.json`. Grid slot `n` starts at `n / target_fps` seconds and uses the latest decoded frame at or before that time. Repeated files can represent a genuine hold. A missing transition needs comparison with the probe and input log.
- Use `slices/<case_id>/window_<id>/` for continuity and `visual/` for settled appearance. Inspect shared frames at split-window boundaries in both jobs. Exclude launch blanks and teardown screens.
- Give transitions at least 0.7 seconds to settle, asynchronous media or web views 1.4–1.6 seconds, and the final screen at least 0.8 seconds before teardown. Prefer the middle of a settled interval and avoid the two frames nearest each boundary.

## Recover a recording

- Keep recorder logs. For a manually managed Simulator recording, retain its process ID, verify startup, signal only that process with `SIGINT` and wait for MP4 finalization before decoding. Never stop recorders by a broad process-name match.
- If the Simulator reports a busy recorder or produces an empty file, shut down and reboot that simulator cleanly. Check its boot state after regression suites, which can reset devices.
- For macOS startup, permission or consent failures, return the diagnostic result to preflight. Only the user can approve system dialogs.
