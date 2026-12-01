---
name: auto-refine
description: >-
  Run autonomous multi-round visual and interactive UI refinement bounded by a
  target round count or wall-clock deadline. Establishes explicit project
  configuration and design principles, records screen video, extracts passthrough
  frames via sorted PTS + pixel diffs, delegates single-frame sequential audits
  to a read-only visual auditor, fixes defects, and checkpoints waves with full
  regression tests. Use when asked to iteratively playtest an app, audit
  animations frame by frame, run overnight visual QA, or polish UI fidelity.
---

# Auto Refine

Act as maintainer and custodian of the target application, protecting both the
maintainer's design philosophy and platform UI guidelines through iterative
recorded playtesting and frame-level visual QA.

Resolve `SKILL_SCRIPTS` via Claude Code's plugin root (`SKILL_SCRIPTS="${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

Store per-session playtest artifacts under `.auto-refine/runs/<session_id>/` inside
the target repository (and ensure `.auto-refine/` is gitignored) so sandboxed
read-only auditors can inspect extracted PNG frames reliably. Each
`(task-name, product-name, platform)` tuple (e.g., `ios`, `ipados`, and `macos`
for the same product) MUST run in an isolated `auto-refine` instance with its
own `<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/` session
directory, containing its own `state.json` and sequential `run-1/`, `run-2/`, ...
subdirectories.

## Step 1: Establish Stop Condition & Session Identity

Before inspecting scenarios or planning Round 1, determine the session parameters
(`task-name`, `product-name`, `platform`, `tz`) and how the run stops.
**MUST NOT** ask the user to review or confirm application exploration paths;
discover and prioritize exploration paths autonomously in Step 2 so refinement
begins immediately.
If the user did **not** specify a clear stop condition, ask immediately
(using `AskUserQuestion` when available) which boundary to enforce:

1. **Fixed Round Count (`rounds`)** — Stop after completing `N` passing rounds
   (e.g., `10`, `20`, `30`).
2. **Wall-Clock Deadline (`until`)** — Run continuously until a specific local
   clock time and timezone (e.g., `07:00 Asia/Shanghai`), keeping a wrap-up
   buffer (default `20` minutes) before the deadline for final regression tests,
   commits, optional device install, and reporting.
3. **Hybrid (`hybrid`)** — Complete at least `N` rounds, then continue adding
   waves until the wall-clock cutoff if time remains.

## Step 2: Initialize Project Config, Controller, Exploration Map & Ledger

1. **Create or validate `.auto-refine/config.json`.**
   - Read [./references/project-config-schema.md](./references/project-config-schema.md).
   - Inspect workspace docs (`AGENTS.md`, README, CI/test scripts, scheme configs)
     to populate `app_name`, `platform`, `target_devices`, `hig_standard`,
     `design_principles`, `auditor_model`, `auditor_reasoning_effort`,
     `record_command` (optional when `ui_test_command` captures video natively),
     `ui_test_command`, `full_test_command`, `static_check_command`,
     `deploy_command`, and `ledger_path`.
   - Ask the user only for fields that cannot be determined reliably from the
     workspace.
   - Persist and validate `.auto-refine/config.json`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py init-config --config .auto-refine/config.json ...
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py validate-config --config .auto-refine/config.json
     ```
2. **Initialize the run state controller (`state.json`) & session directory:**
   ```bash
   # Allocate <session_dir>/run-1/ first:
   python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_ios_probe.py init-session \
     --runs-root .auto-refine/runs \
     --task "<task-name>" --product "<product-name>" --platform "<platform>" --tz "UTC"

   # Example: rounds mode inside the isolated session directory
   python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py init \
     --state "$session_dir/state.json" \
     --config .auto-refine/config.json \
     --mode rounds --rounds 20
   ```
   Also support `--mode until --until 07:00 --tz Asia/Shanghai --buffer-minutes 20`
   on `$session_dir/state.json` for wall-clock deadline runs.
3. **Autonomously Discover Exploration Paths (`exploration_map.json`):**
   - Follow [./references/exploration-path-discovery.md](./references/exploration-path-discovery.md)
     and [./references/comparison-report.md](./references/comparison-report.md).
   - Initialize `$session_dir/exploration_map.json` via
     `${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/exploration_map.py init`.
   - Launch or inspect the running application's **Accessibility Tree**
     (macOS via `cua-driver`, iOS/iPadOS via `XCTest` accessibility hierarchy,
     Web via Playwright/DevTools accessibility snapshot), supplemented by design
     specs, navigation source code, and existing tests, to infer reachable
     screens and valid user actions on each control.
   - Seed initial prioritized **exploration paths** (`upsert-screen`, `upsert-path`)
     and begin optimizing the highest-priority path immediately without waiting
     for user confirmation; expand the map incrementally whenever new screens or
     flows are discovered mid-campaign.
4. **Initialize the playtest ledger (`ledger_path`).**
   - Create or resume `playtest-ledger.md` using
     [./references/ledger-template.md](./references/ledger-template.md), recording
     the Design Charter from `design_principles` and `hig_standard`.

## Step 3: Gated Wave Loop

Organize execution into waves (default `5` distinct rounds per wave, escalating
from core flows to edge/empty/error states, rapid viewport/orientation shifts,
keyboard/input ergonomics, and all media/content types).

Before planning each wave, run the wave-level controller gate:

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py check --state .auto-refine/state.json --for-wave
```

When `estimated_additional_rounds <= 2`, also check before starting each
individual round (without `--for-wave`):

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py check --state .auto-refine/state.json
```

- Exit `0` (`action == "continue"`): Execute up to `recommended_wave_size` rounds.
- Exit `10` (`action == "wrap_up"`): Stop starting new rounds immediately and
  proceed to **Step 4: Wrap-Up**.

For each round inside a wave (using `<session_dir>/run-<N>`), bind the round to an
active `path_id` from `$session_dir/exploration_map.json` (preferring
`exploration_map.py summary`'s `next_pending_path`):

1. **Delegate Execution & Capture via Isolated Subagent (`ui-capture` skill)**
   - Follow [./references/recording-pitfalls.md](./references/recording-pitfalls.md)
     and [./references/continuity-probe.md](./references/continuity-probe.md).
   - Delegate test execution, platform instrumentation, and synchronized screen
     recording to an isolated execution subagent (or `relay-operator` for
     macOS `pilot-macos27` guests: compile `.app` + `build_macos_probe.py` on host,
     stage into VM, run `record_macos_probe.py record-case --recorder cua-driver`,
     and extract `run-<N>/` back to host) equipped with the **`ui-capture` skill**,
     keeping raw build and runner output out of the main agent's context window.
     (On macOS, `AutoRefineMacContinuityProbe` covers mouse clicks/drags, keyboard
     events, trackpad/AppKit gestures, scroll, animations, and windows; joystick /
     game-controller events are TBD.)
   - For `relay-operator` runs (`mcp-relay v0.23+`), prefer declaring `run-<N>`
     directly as a directory extraction on `relay_acquire` and consume the exact
     `extractions[].destination` path returned by `relay_finish` (never blindly
     search `relay-evidence/` with `find -name`). If any archive must be
     unpacked on the host, ALWAYS execute the shell command with
     `set -euo pipefail`, verify `test -f "$ARCHIVE"` before calling `tar` or
     `bsdtar`, and redirect stdin from `/dev/null` (`</dev/null`) so an empty
     path can never block waiting on PTY stdin.
   - Confirm the subagent populated `run_manifest.json` and `cases/<case_id>/`
     (`video.mp4`, `recording_meta.json`, `test.log`, and `probe.jsonl` whenever
     instrumentation is attached).

2. **Deterministically Slice Native Frames & Plan Audit Jobs**
   - **MUST NOT** resample by wall-clock intervals (`-r fps`), and **MUST NOT**
     apply hardcoded pixel-diff anomaly thresholds.
   - When the run contains `cases/` under `run-<N>` (or `probe.jsonl`), run the
     deterministic job planner:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/prepare_audit_jobs.py --run-dir "$run_dir"
     ```
     This maps `CLOCK_UPTIME_RAW` probe intervals onto 1-to-1 decoded I/P/B
     frames via backward `floor` (start) and forward `ceil` (end), exports PNGs
     into `slices/`, packs heavy windows onto dedicated jobs and light windows
     into shared batches, and writes `audit_plan.json`.
   - For legacy single-video captures without `run_manifest.json` / `cases/`, fall
     back to `extract_frames.py "$round_dir/video.mp4" "$round_dir/frames" --test-log "$round_dir/test.log"`.
   - On the first capture of a `path_id`, record its initial whole-path baseline
     in `exploration_map.json` via `exploration_map.py record-baseline` (so
     retries never overwrite the original Before state).

3. **Infer Continuity Semantics & Fan Out Blind `visual-auditor` Jobs (1 PNG Per Turn)**
   - Inspect target UI source code for each job in `audit_plan.json` to infer
     what visual states and motion continuity properties must hold (e.g., shared
     bar fade/motion, interactive drag handoff to spring settling).
   - Dispatch read-only blind `visual-auditor` instances sequentially or in
     parallel across jobs (never passing target source code to the auditor):
- Delegate to the `visual-auditor` subagent via the `Agent` tool (configured read-only with `tools: Read`, `disallowedTools: Write, Edit, Bash`, `model: opus`, and `effort: high`, overridable from `auditor_model` in `.auto-refine/config.json`).
- Up to 2–3 `visual-auditor` instances MAY run in parallel when auditing batch-recorded scenarios or independent focus ranges within a round.
- Pass explicit **Intentional Design Context** in every auditor prompt so deliberate platform or layout behaviors are never misflagged.
- Require the auditor to inspect **strictly one PNG per turn** via `Read` and return exact frame filenames, `PASS`/`FAIL`, `FRAME MISMATCH` alerts, and pixel evidence.

4. **Capture Before Evidence, Fix, Re-Record & Capture After Evidence**
   - Whenever the auditor uncovers a genuine visual, layout, contrast, flicker,
     clipping, motion, or state defect, **immediately** call
     `exploration_map.py record-defect` (`--status open`, `--category static|motion`,
     attaching `--before-frame`, **`--annotations-json`** with normalized defect
     regions—preferring normalized Accessibility Tree element bounds when
     available, otherwise the `visual-auditor` bounding boxes—and, for `motion`
     defects, `--before-video` + `--before-start`/`--before-end`) **before**
     modifying application code.
   - Fix the defect, record any failed retry (`--status fail`) if tracking
     intermediate retries, and re-run capture + extraction + audit until the
     path passes cleanly.
   - Once verified passing, attach `after` evidence (`exploration_map.py record-defect --status fixed ...`),
     record the whole-path `final` overview snapshot (`exploration_map.py record-final`),
     and mark the path `passed` (`exploration_map.py set-path-status --status passed`).
   - Record the passing round telemetry:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py record-round \
       --state "$session_dir/state.json" \
       --wave 1 --round-id round_01 --status pass \
       --duration-sec 95 \
       --audited-frames .auto-refine/runs/round_01/audited/frame_00120.png,.auto-refine/runs/round_01/audited/frame_00245.png
     ```

5. **Bank Each Passed Wave & Refresh Comparison Report**
   - Build or refresh the offline Before/After comparison report **before**
     pruning raw dumps so all referenced frames and motion clips are safely
     copied into `$session_dir/report/media/`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/build_report.py --session-dir "$session_dir"
     ```
   - Archive verified frames into `audited/` and prune raw PNG dumps (never
     delete `$session_dir/report/` or `$session_dir/exploration_map.json`):
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/archive_wave.py \
       --base-dir .auto-refine/runs \
       --keep round_01:frame_00120.png,frame_00245.png \
       --prune-rounds round_01
     ```
   - Update `playtest-ledger.md` with audited frame references and code paths.
   - Run `static_check_command` (if configured) and `full_test_command`.
   - Commit the verified wave cleanly and record the wave checkpoint:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py record-wave \
       --state "$session_dir/state.json" \
       --wave 1 --commit <git_sha> --rounds round_01,round_02,round_03,round_04,round_05
     ```
   - Re-boot target simulators if the full test suite shut them down.

## Step 4: Wrap-Up

1. If a late check uncovers a systemic multi-module gap near cutoff, document
   concrete evidence and affected paths in `playtest-ledger.md` under Deferred
   Architectural Follow-Ups instead of rushing an unstable rewrite, and mark any
   unresolved defect/path `deferred` in `exploration_map.json`.
2. Run `static_check_command` and `full_test_command` after final edits and
   verify a clean VCS working tree.
3. Run `deploy_command` (if configured and a target device is attached).
4. Generate the final **100% offline Before/After comparison report** and ensure the
   per-project streaming dev server is running (reusing the single server across runs):
   ```bash
   python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/build_report.py --session-dir "$session_dir"
   python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/serve_reports.py ensure \
     --runs-root "$(dirname "$session_dir")" \
     --session "$(basename "$session_dir")"
   ```
5. Read `refine_controller.py status --state "$session_dir/state.json"`,
   `exploration_map.py summary --map "$session_dir/exploration_map.json"`,
   and `playtest-ledger.md`, then deliver a concise final report with completion
   timestamp, exploration path coverage, fixed issues summary, test results,
   commits, device deploy status, the **direct streaming URL for this run**
   (`/runs/<session_id>/` returned by `serve_reports.py ensure`) plus the
   **Project Runs Hub URL** (`/`), and clickable links to
   `"$session_dir/report/index.html"` (interactive offline comparison report),
   `"$session_dir/report/summary.md"`, and `playtest-ledger.md`.
