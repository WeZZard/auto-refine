# Recording, Frame Timing & Recovery Pitfalls

Operational guardrails derived from long-horizon UI playtesting runs:

## 1. VFR vs. CFR Recordings & B-Frame PTS Reordering
- Mobile simulators often output **variable frame rate (VFR)** video: static
  screens emit 1 packet spanning several seconds, while animations burst at
  60–120 fps. Browser/desktop recorders typically output **constant frame rate
  (CFR)** video where static screens emit identical consecutive frames.
- **Never compute frame numbers as `t * fps`.** Always extract decoded frames
  with `-fps_mode passthrough` and examine `sorted(pts)` from `ffprobe`.
- H.264/HEVC B-frames appear out of order in raw `ffprobe packet=pts_time`
  output (decode order != presentation order). Always read decoded
  `frame=pts_time,pict_type` directly (never `best_effort_timestamp_time`, which
  can fall back to lagging `pkt_dts_time` on consecutive duplicate `pts_time`
  frames) and expand VFR holds via POSIX hard links rather than symlinks.
- Use `extract_frames.py`, which fuses sorted-PTS analysis with downscaled L1
  pixel diffs (`compute_frame_diffs`) so VFR, CFR, and hybrid captures produce
  accurate settled holds and 3-frame motion burst triples.

## 2. UI Log Event Alignment (`t = X.XXs` & `--log-align`)
- `extract_frames.py`'s default `--log-regex` matches lines starting with
  `t = <seconds>s <event>` (e.g., `  t = 1.25s Tap Save` or `t = 5s Done`).
  If your test runner uses a different timestamp format, pass a custom
  `--log-regex` with `group(1)` = seconds and `group(2)` = event label.
- `--log-align tail` (default) anchors the final log event to `sorted_pts[-1]`.
  On VFR captures with a long static hold before teardown, `sorted_pts[-1]`
  reflects the last *changed* video frame rather than recorder stop time; pass
  `--log-align head` when `t = 0.00s` matches video start (`sorted_pts[0]`).

## 3. Settle Delays & Avoiding Boundary Frames
- UI test drivers (`XCTest`, Playwright, Appium) frequently report "idle"
  before asynchronous web views (`WKWebView`, SPAs), video posters, software
  keyboards, or spring animations settle cleanly.
- Sleep `>= 0.7s` after UI transitions, `>= 1.4–1.6s` after async web/media
  loads, and `>= 0.8s` at the end of a scenario before test teardown so the final
  frame does not capture a terminated app or home screen.
- Pick static inspection frames from the middle of a settled plateau, avoiding
  the first and last 2 frames around a transition.

## 4. Recorder Process Hygiene
- Never run `pkill -f "recordVideo"` inside a shell command whose own command line
  contains the string `"recordVideo"`. Track `$REC_PID` directly instead.
- Redirect recorder stderr to `.auto-refine/runs/<round_id>/rec.log` (not
  `/dev/null`). After launching the recorder in background and waiting `1s`,
  verify `kill -0 "$REC_PID"` is alive before starting the UI test.
- Always stop recording cleanly with `kill -INT "$REC_PID"` followed by `wait
  "$REC_PID"` so the MP4 `moov` atom flushes before `ffmpeg`/`ffprobe` run. If
  a simulator recorder locks with `Resource busy` or `0` bytes, shut down and
  re-boot the simulator cleanly.

## 5. Simulator Reset After Regression Suites & Compaction Resume
- Full test suites (such as `xcodebuild test` clones) may shut down or reset
  active simulators. Always verify and boot the target simulator before starting
  the next wave.
- Persist every round, wave, commit SHA, and audited frame list inside
  `.auto-refine/state.json` via `refine_controller.py`. If context compaction
  occurs mid-run, read `refine_controller.py status --state .auto-refine/state.json`
  and `playtest-ledger.md` to resume from the exact next unbanked wave.
