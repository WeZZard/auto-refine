# Recording, Frame Timing & Recovery Pitfalls

Operational guardrails derived from long-horizon UI playtesting runs:

## 1. VFR vs. CFR Recordings & B-Frame PTS Reordering

- Mobile simulators often output **variable frame rate (VFR)** video: static screens emit 1 packet spanning several seconds, while animations burst at 60–120 fps. Browser/desktop recorders typically output **constant frame rate (CFR)** video where static screens emit identical consecutive frames.
- **Never compute frame numbers as `t * fps`.** Always extract decoded frames with `-fps_mode passthrough` and examine `sorted(pts)` from `ffprobe`.
- H.264/HEVC B-frames appear out of order in raw `ffprobe packet=pts_time` output (decode order != presentation order). Always read decoded `frame=pts_time,pict_type` directly (never `best_effort_timestamp_time`, which can fall back to lagging `pkt_dts_time` on consecutive duplicate `pts_time` frames) and expand VFR holds via POSIX hard links rather than symlinks.
- Use `autorefine.py capture slice`, which aligns decoded frame PTS against continuity-probe intervals to produce deterministic 0-based fixed-FPS PNG slices (`slices/`) and `audit_plan.json`.

## 2. Settle Delays & Avoiding Boundary Frames

- UI test drivers (`XCTest`, Playwright, Appium) frequently report "idle" before asynchronous web views (`WKWebView`, SPAs), video posters, software keyboards, or spring animations settle cleanly.
- Sleep `>= 0.7s` after UI transitions, `>= 1.4–1.6s` after async web/media loads, and `>= 0.8s` at the end of a scenario before test teardown so the final frame does not capture a terminated app or home screen.
- Pick static inspection frames from the middle of a settled plateau, avoiding the first and last 2 frames around a transition.

## 3. Recorder Process Hygiene

- Never run `pkill -f "recordVideo"` inside a shell command whose own command line contains the string `"recordVideo"`. Track `$REC_PID` directly instead.
- Redirect recorder stderr to `.auto-refine/runs/<round_id>/rec.log` (not `/dev/null`). After launching the recorder in background and waiting `1s`, verify `kill -0 "$REC_PID"` is alive before starting the UI test.
- Always stop recording cleanly with `kill -INT "$REC_PID"` followed by `wait "$REC_PID"` so the MP4 `moov` atom flushes before `ffmpeg`/`ffprobe` run. If a simulator recorder locks with `Resource busy` or `0` bytes, shut down and re-boot the simulator cleanly.

## 4. Simulator Reset After Regression Suites & Compaction Resume

- Full test suites (such as `xcodebuild test` clones) may shut down or reset active simulators. Always verify and boot the target simulator before starting the next wave.
- Persist every round, wave, commit SHA, and audited frame list inside `.auto-refine/state.json` via `autorefine.py session`. If context compaction occurs mid-run, read `autorefine.py session status --state .auto-refine/state.json` and `playtest-ledger.md` to resume from the exact next unbanked wave.
