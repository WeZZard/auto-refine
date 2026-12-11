---
name: auto-refine
description: >-
  Run autonomous multi-round visual and interactive UI refinement bounded by a target round count or wall-clock deadline. Establishes explicit project configuration and design principles, records screen video, extracts passthrough frames via sorted PTS + pixel diffs, delegates single-frame sequential audits to a read-only visual auditor, fixes defects, and checkpoints waves with full regression tests. Use when asked to iteratively playtest an app, audit animations frame by frame, run overnight visual QA, or polish UI fidelity.
---

# Auto Refine

Act as maintainer and custodian of the target application, protecting both the maintainer's design philosophy and platform UI guidelines through iterative recorded playtesting and frame-level visual QA.

Resolve `SKILL_SCRIPTS` via Claude Code's plugin root (`SKILL_SCRIPTS="${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

Store per-session playtest artifacts under `.auto-refine/runs/<session_id>/` inside the target repository (and ensure `.auto-refine/` is gitignored) so sandboxed read-only auditors can read extracted PNG frames reliably. Run each `(task-name, product-name, platform)` tuple (e.g., `ios`, `ipados`, `macos`) in an isolated `auto-refine` instance with its own `<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/` directory holding `state.json`, `exploration_map.json`, and `run-1/`, `run-2/`, ....

## Step 1: Establish Stop Condition & Session Identity

Determine session identity (`task-name`, `product-name`, `platform`, `tz`) and the stop boundary before Round 1. **MUST NOT** ask the user to review or confirm exploration paths; discover and prioritize them autonomously in Step 2 so refinement begins immediately. If no stop boundary was given, ask immediately (using `AskUserQuestion` when available):

1. **Fixed Round Count (`rounds`)** — Stop after `N` passing rounds (e.g., `10`, `20`, `30`).
2. **Wall-Clock Deadline (`until`)** — Run until a local clock time and timezone (e.g., `07:00 Asia/Shanghai`), reserving a wrap-up buffer (default `20` min) for final regression tests, commits, optional device deploy, and reporting.
3. **Hybrid (`hybrid`)** — Complete at least `N` rounds, then keep adding waves until the wall-clock cutoff if time remains.

## Step 2: Initialize Project Config, Controller, Exploration Map & Ledger

1. **Create or validate `.auto-refine/config.json`.**
   - Read [./references/project-config-schema.md](./references/project-config-schema.md).
   - Infer required and optional fields (`app_name`, `platform`, `target_devices`, `hig_standard`, `design_principles`, `auditor_model`, `auditor_reasoning_effort`, `record_command`, `ui_test_command`, `full_test_command`, `static_check_command`, `deploy_command`, `ledger_path`) from workspace docs (`AGENTS.md`, README, CI/test scripts, scheme configs), asking the user only for fields that cannot be determined reliably.
   - Persist and validate via `refine_controller.py init-config` and `validate-config`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py init-config --config .auto-refine/config.json [--ledger-target <target>] ...
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py validate-config --config .auto-refine/config.json
     ```
2. **Bootstrap the session directory & run controller (`state.json`).**
   - Allocate `<session_dir>/run-1/`, write `$session_dir/state.json` + `.auto-refine/active_session.json`, and (when `<root_screen>` is already known) initialize `$session_dir/exploration_map.json` in one call:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py bootstrap-session \
       --config .auto-refine/config.json --task "<task-name>" \
       --mode rounds --rounds 20 [--root-screen <root_screen>]
     ```
     Also supports `--mode until --until 07:00 --tz Asia/Shanghai --buffer-minutes 20` or `--mode hybrid`. Individual `record_ios_probe.py init-session` and `refine_controller.py init` subcommands remain available separately.
3. **Autonomously Discover Exploration Paths (`exploration_map.json`).**
   - Follow [./references/exploration-path-discovery.md](./references/exploration-path-discovery.md) and [./references/comparison-report.md](./references/comparison-report.md).
   - If not initialized during `bootstrap-session`, run `${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/exploration_map.py init --root-screen <root_screen>` at the single launch screen.
   - Inspect the live **Accessibility Tree** (macOS via `cua-driver` including `AXMenuBar` / `AXMenuItem` shortcuts and `AXMain` / `AXFocused` / `AXFocusedUIElement` focus attributes; iOS/iPadOS via `XCTest`; Web via Playwright/DevTools), supplemented by design specs, navigation source code, and existing tests.
   - On `macos`, explicitly seed desktop keyboard-ergonomics paths exercising `Cmd+,`, `Cmd+W`, `Esc`, `Return`, `Space`, `Tab` / `Shift+Tab` focus-loop traversal, and arrow-key container navigation alongside pointer flows.
   - Seed prioritized connected paths via `upsert-path` (canonical snake_case `screen_id` slugs, non-empty `steps`, `--conditions-json` / `--tags` for device/orientation/Dark Mode/Dynamic Type variants, `--focus-screen` for `Entrance Overview`, and `--direct-entry` only for direct non-root launches lacking prior solid steps; never pre-register unlinked `upsert-screen` nodes), run `${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/exploration_map.py validate --map "$session_dir/exploration_map.json"`, begin optimizing the highest-priority path immediately without user confirmation, and expand connected paths incrementally mid-run.
4. **Initialize the playtest ledger (`ledger_path`).**
   - Create or resume `playtest-ledger.md` per [./references/ledger-template.md](./references/ledger-template.md), recording the Design Charter from `design_principles` and `hig_standard`.
5. **Run the `preflight` skill before Step 3.**

## Step 3: Gated Wave Loop

Organize runs into waves (default `5` distinct rounds per wave, escalating from core flows to edge/empty/error states, viewport/orientation shifts, keyboard/input ergonomics, and all media/content types). Gate each wave via `refine_controller.py check` (and gate each individual round without `--for-wave` whenever `estimated_additional_rounds <= 2`):

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py check --session-dir "$session_dir" --for-wave
```

- **Exit `0` (`continue`)**: Execute up to `recommended_wave_size` rounds, binding each `<session_dir>/run-<N>` to an active `path_id` (preferring `exploration_map.py summary`'s `next_pending_path`).
- **Exit `10` (`wrap_up`)**: Stop starting rounds and jump to **Step 4: Wrap-Up**.

1. **Delegate Execution & Capture via Isolated Subagent (`ui-capture` skill).**
   - Follow [./references/recording-pitfalls.md](./references/recording-pitfalls.md), [./references/continuity-probe.md](./references/continuity-probe.md) (Section 3 covers capability- & `exclusive`-gated remote offload via `stage_workspace.py`, `mcp-relay v0.23+` `extractions[].destination` without blind `find`, and `set -euo pipefail` + `test -f "$ARCHIVE"` + `</dev/null` for any archive unpack), and [./references/work-queue.md](./references/work-queue.md).
   - Delegate test execution, instrumentation, and synchronized recording to an isolated subagent (or verified `exclusive` external worker) equipped with `ui-capture`, and confirm `run_manifest.json` plus `cases/<case_id>/{video.mp4,recording_meta.json,test.log,probe.jsonl,input_events.jsonl}`.
   - Never write an ad-hoc capture driver that bypasses `ui-capture`. Its Input Event Contract requires each input class (pointer, keys, touches, gestures, device controls and motion) to reach the app through its real event path; accessibility actions are allowed only for typing text. Do not audit or bank a case whose `input_events.jsonl` shows a non-text `accessibility` input, or whose case failed with `hardware_input_unavailable`; report the gap instead.
2. **Deterministically Slice Native Frames & Plan Audit Jobs.**
   - **MUST NOT** resample by wall-clock intervals (`-r fps`) or apply hardcoded pixel-diff anomaly thresholds.
   - When frames were already sliced inside an external `exclusive` worker and extracted to `$run_dir`, run `python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/prepare_audit_jobs.py --rebase-only --run-dir "$run_dir"` (zero `ffmpeg`, unqueued). Otherwise run `python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/prepare_audit_jobs.py --run-dir "$run_dir"` (self-queued on the local `test` queue; maps `CLOCK_UPTIME_RAW` intervals onto decoded I/P/B frames into `slices/` and `audit_plan.json`; fall back to `extract_frames.py` for legacy single-video captures without `cases/`).
   - On the first capture of a `path_id`, save its initial baseline via `exploration_map.py record-baseline` so retries never overwrite Before state.
3. **Infer Continuity Semantics & Fan Out Blind `visual-auditor` Jobs (1 PNG Per Turn).**
   - Inspect target UI source code per job in `audit_plan.json` to infer visual states and motion continuity invariants.
   - On `macos`, include explicit desktop **Intentional Design Context** in every auditor prompt—stating whether the main window should be active and key or intentionally dimmed behind a modal sheet or secondary window, and which controls hold keyboard focus targets during `Tab` / `Shift+Tab` traversal.
   - Dispatch read-only blind `visual-auditor` instances (never passing target source code to the auditor):
- Delegate to the `visual-auditor` subagent via the `Agent` tool (configured read-only with `tools: Read`, `disallowedTools: Write, Edit, Bash`, `model: opus`, and `effort: high`, overridable from `auditor_model` in `.auto-refine/config.json`).
- Up to 2–3 `visual-auditor` instances MAY run in parallel when auditing batch-recorded scenarios or independent focus ranges within a round.
- Pass explicit **Intentional Design Context** in every auditor prompt so deliberate platform or layout behaviors are never misflagged.
- Require the auditor to inspect **strictly one PNG per turn** via `Read` and return exact frame filenames, `PASS`/`FAIL`, `FRAME MISMATCH` alerts, and pixel evidence.
4. **Capture Before Evidence, Fix, Re-Record & Capture After Evidence.**
   - Follow [./references/comparison-report.md](./references/comparison-report.md) Section 1: **before** editing code, record each auditor-confirmed defect via `exploration_map.py record-defect --status open --round-id <round_id>` (`static|motion`, canonical `--scene-screen`, valid `--step-index`, `--before-frame`, normalized `--annotations-json` preferring Accessibility Tree bounds over auditor boxes, plus `--before-video`/`--before-start`/`--before-end` for `motion`).
   - Fix, log optional `--status fail` retries, and re-audit until passing.
   - Record verified `after` evidence via `record-defect --status fixed` with `1–3` concise, grammatically complete, plain-language `--what-changed` bullets in **Change-First, Condition-After** order (excluding `Verified PASS`, `run-N`, `frame_NNNNN.png`, raw enum suffixes, and source symbols; put code details in `--fix-summary` and `--changed-files`), then call `record-final`, `set-path-status --status passed`, and `refine_controller.py record-round`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py record-round \
       --session-dir "$session_dir" --wave 1 --round-id round_01 --path-id "<path_id>" \
       --status pass --duration-sec 95 --audited-frames <csv_paths>
     ```
5. **Bank Each Passed Wave & Refresh Comparison Report.**
   - Validate the single-root map and rebuild the offline comparison report **before** pruning so `report/media/` copies all frames and clips:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/exploration_map.py validate --map "$session_dir/exploration_map.json"
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/build_report.py --session-dir "$session_dir"
     ```
   - Archive verified frames and prune raw dumps via `archive_wave.py` (never deleting `$session_dir/report/` or `$session_dir/exploration_map.json`), update `playtest-ledger.md`, run `static_check_command` and `full_test_command` (in the external `exclusive` worker when offloaded, or via `work_queue.py` `test` queue when local), commit the verified wave, land on a shared branch only through that branch's `merge-<hash>` queue (`work_queue.py run --merge-target`), record the checkpoint via `refine_controller.py record-wave`, and re-boot simulators if shut down. Follow [./references/work-queue.md](./references/work-queue.md) and never add custom locks.

## Step 4: Wrap-Up

1. Near cutoff, document late systemic multi-module gaps in `playtest-ledger.md` under Deferred Architectural Follow-Ups instead of rushing an unstable rewrite, and mark unresolved defects/paths `deferred` in `exploration_map.json`.
2. Run `static_check_command` and `full_test_command` and confirm a clean VCS working tree.
3. Run `deploy_command` if configured and a target device is attached.
4. Finalize the **100% offline Before/After comparison report**, ensure the singleton per-project streaming server, and collect consolidated status JSON:
   ```bash
   python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py finalize-session --session-dir "$session_dir"
   ```
   (Runs `exploration_map.py validate`, `build_report.py`, `serve_reports.py ensure`, `refine_controller.py status`, and `exploration_map.py summary` together.) Read `playtest-ledger.md` and deliver a concise final report containing the completion timestamp, exploration path coverage, fixed issues summary, test results, commits, deploy status, the **direct session streaming URL** (`/runs/<session_id>/`), the **Project Sessions Hub URL** (`/`), and clickable links to `"$session_dir/report/index.html"`, `"$session_dir/report/summary.md"`, and `playtest-ledger.md`.
