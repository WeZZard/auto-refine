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
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py init-config --config .auto-refine/config.json [--ledger-target <target>] ...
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
     --session-dir "$session_dir" \
     --config .auto-refine/config.json \
     --mode rounds --rounds 20
   ```
   Also support `--mode until --until 07:00 --tz Asia/Shanghai --buffer-minutes 20`
   on `$session_dir/state.json` for wall-clock deadline runs.
3. **Autonomously Discover Exploration Paths (`exploration_map.json`):**
   - Follow [./references/exploration-path-discovery.md](./references/exploration-path-discovery.md)
     and [./references/comparison-report.md](./references/comparison-report.md).
   - Initialize `$session_dir/exploration_map.json` with the application's single launch screen via
     `${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/exploration_map.py init --root-screen <root_screen>`.
   - Launch or inspect the running application's **Accessibility Tree**
     (macOS via `cua-driver` including `AXMenuBar` / `AXMenuItem` shortcuts and
     `AXMain` / `AXFocused` / `AXFocusedUIElement` focus attributes, iOS/iPadOS
     via `XCTest` accessibility hierarchy, Web via Playwright/DevTools
     accessibility snapshot), supplemented by design specs, navigation source
     code, and existing tests, to infer reachable screens and valid user
     actions on each control.
   - On `macos`, explicitly seed desktop keyboard-ergonomics paths covering
     standard shortcuts (`Cmd+,`, `Cmd+W`, `Esc`, `Return`, `Space`) plus
     `Tab` / `Shift+Tab` focus-loop and arrow-key traversal alongside pointer
     flows.
   - Seed initial prioritized **exploration paths** (`upsert-path` with canonical
     snake_case `screen_id` slugs and non-empty `steps`; use `--conditions-json` /
     `--tags` for device, orientation, Dark Mode, or Dynamic Type variants,
     `--focus-screen` for `Entrance Overview`, and `--direct-entry` only when
     launching directly into a non-root screen without prior solid steps), run
     `${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/exploration_map.py validate --map "$session_dir/exploration_map.json"`,
     and begin optimizing the highest-priority path immediately without waiting
     for user confirmation; never pre-register unlinked `upsert-screen` entries
     without steps, and expand the map incrementally with connected paths whenever
     new screens or flows are discovered mid-campaign.
4. **Initialize the playtest ledger (`ledger_path`).**
   - Create or resume `playtest-ledger.md` using
     [./references/ledger-template.md](./references/ledger-template.md), recording
     the Design Charter from `design_principles` and `hig_standard`.
4. **macOS Pre-Run Environment & Setup Gate (`platform == "macos"` only):**
   Run this mandatory gate before Step 3 so `ui-capture` subagents stay strictly
   non-interactive:
   - **Stage A (`CK-1` — Resolve Target Topology First):** Read the user's current
     instructions and machine-local preferences at `~/.config/auto-refine/macos-env.json`
     (`python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py env-config --show`) — NEVER
     store personal VM paths or host-local topology inside shared `.auto-refine/config.json`.
     - Check `declined_vm_recommendation`: if `true`, do NOT re-prompt or
       recommend switching to an isolated VM unless the user explicitly asks to
       revisit VM setup (clearing with `env-config --clear-vm-decline`). If the
       user declines a VM recommendation during `CK-1`, persist
       `python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py env-config --decline-vm`.
     - Proactively detect available macOS virtualization (local hypervisors such as
       Tart/UTM/Parallels/VMware/VirtualBuddy/Lume, or `mcp-relay` via read-only
       `relay_probe(scope="host")` and `relay_acquisition_capabilities`). Do NOT use
       `relay_search` to assume `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app`
       is missing (image scanners only catalog `/Applications`). When ranking
       `mcp-relay` cluster images, pipe candidates through
       `python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py rank-images --input - [--required-os <ver>]`
       to prefer `required_os` matches, full node sync (`synced_nodes == total_nodes`
       and `synced_ratio`), newest OS version, and highest `acquirable` capacity.
       Audit cluster replication parity and restrict lease targets to synced nodes with
       `python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py audit-cluster-sync --input - [--image <line>] [--format table]`,
       and complete image sync on lagging nodes before opening general scheduling.
     - Persist any confirmed mode (`local`, `isolated-vm`, `physical-mac`),
       `--provider`, `--target`, and `--os-version` (e.g., `macos26`, `macos27`)
       via `env-config --mode ... [--os-version ...]`. `macos-env.json` maintains
       independent `"targets"` records keyed by `<mode>:<provider_scope>:<provider>:<target>:<os_version>`,
       so switching from standalone single-host VMs to a cluster (`migration_recheck_required`),
       switching OS versions, or falling back to `local` isolates and preserves per-target
       verification state cleanly.
   - **Stage B (`CK-2` — Target-Scoped Read-Only Doctor & Probe Compatibility):**
     Execute inside the resolved target environment (local Mac, acquired VM guest,
     or physical Mac):
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py doctor [--check-update] [--check-probe-compat --target-app <path>]
     ```
     - `--check-update` (or `record_macos_probe.py check-update`) is strictly
       non-blocking: network errors or timeouts return `"checked": false` and
       NEVER alter `doctor`'s exit code.
     - **Exit `0` (`ready`)**: Skip Setup completely with zero file writes or installs
       and proceed immediately to Step 3.
     - **Exit `17` (`probe_compat_failed` from `--check-probe-compat` or `check-probe-compat`)**:
       Compiler (`xcrun --find clang`) is unavailable or the target `.app` enables
       Hardened Runtime without `com.apple.security.cs.disable-library-validation`
       or `com.apple.security.get-task-allow`. Either rebuild with
       `relaxed_debug_signing`, execute inside an `isolated_vm`, or fall back to
       `--probe-mode off` for visual-only capture.
     - **Exit `11`/`12`/`13`/`15` (local mode)**: Activate one-time Setup for the
       specific failure only (`install-recorder` with `--remove-legacy-applications`
       when `13`; `request-permission` when `15` without
       `system_consent_modal_present`), then re-run `doctor`. When `15` reports
       `system_consent_modal_present`, ask the user to click **Allow** and wait
       for them before re-running `doctor`; do not start Step 3 until it exits `0`.
     - **Non-zero in `isolated-vm` or `physical-mac`**: Stop before waves and follow
       [./references/macos-vm-setup.md](./references/macos-vm-setup.md). For
       `isolated-vm` exit `15` consent modals, offer interactive VNC console
       assistance (`relay_console_open` / `relay_console_resolve`) **ONLY** when
       `relay_acquisition_capabilities` confirms interactive VNC console support
       on a VM guest (where the user clicks **Allow**); otherwise fall back to
       standard offline VM or physical-display instructions.
     - **Clean uninstall**: When retiring a host or VM recorder setup, run
       `python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py uninstall-recorder [--purge-config] [--dry-run]`
       to stop running `AutoRefineMacRecorder` processes and remove the `.app`
       bundle, `~/.cache/auto-refine`, and optionally `macos-env.json`.

   > [!IMPORTANT]
   > **Suggest Ways to Avoid macOS Screen Recording Re-Prompts (Suggest, Never Run):**
   > macOS 15+ asks twice before unattended capture. It asks again after
   > `AutoRefineMacRecorder` goes **30 days without a capture**. Brief the
   > user on both traps, then surface the re-prompt options that fit the
   > resolved mode. `doctor` exit `15` catches any re-prompt an option did not stop.
   >
   > - **When to brief:** trigger once whenever:
   >   1. The user asks to prepare, bake, or configure a macOS VM image
   >      (`isolated-vm`) or remote test Mac (`physical-mac`);
   >   2. Stage A (`CK-1`) persists a mode for the first time **or changes
   >      `macos_execution_mode` or `vm_target`** (such as migrating from
   >      `local` to `isolated-vm`, or switching to a newly created VM base image);
   >   3. One-time Setup runs in Stage B (`CK-2`); or
   >   4. `doctor` exits `15` (including `system_consent_modal_present`) in any mode.
   >   Brief once per mode/target transition or Setup/consent event; do not
   >   repeat on subsequent `doctor` exit `0` runs against the same unchanged target.
   > - **Trap 1 — Two-step approval:** the System Settings toggle is only
   >   step 1. The second dialog (*"AutoRefineMacRecorder is requesting to bypass the system private window picker and directly access your screen and audio"*)
   >   appears on the first real capture. Tell the user to run `doctor` in the target GUI,
   >   click **Allow**, and confirm exit `0` **before** saving any VM base image or
   >   snapshot.
   > - **Trap 2 — 30-day re-prompt:** a daily-use Mac rarely sees it, because
   >   regular captures keep resetting the timer. A recorder left idle for
   >   30 days, or a VM image saved more than 30 days ago, shows the dialog
   >   again on its next capture.
   > - **How to surface re-prompt options (`RO`):**
   >   - **Interactive Setup / VM Image Baking (`doctor != 0`, or the user is preparing/configuring a VM image or host):**
   >     explain Trap 1 and Trap 2 in visible text first, then pop up a
   >     single-select option picker (using `AskUserQuestion` when available) listing the options
   >     that fit the target mode (for `isolated-vm` VM images: `RO-2`, `RO-3`,
   >     `RO-4`, plus *Skip for now*; for `local` / `physical-mac`: `RO-1`,
   >     `RO-3`, `RO-4`, plus *Skip for now*). After the user chooses an option,
   >     copy **only that selected option's** ready-to-run steps from
   >     [./references/macos-vm-setup.md](./references/macos-vm-setup.md)
   >     (*Avoiding the 30-Day Re-Prompt*) into your message.
   >   - **Already-Ready Target Switch (`doctor` exits `0` right after `CK-1` sets or switches `mode` / `vm_target` during a playtest run):**
   >     do **not** block Step 3 with a picker; emit a short non-blocking note
   >     naming the mode-matching `RO-*` options (pointing to
   >     `./references/macos-vm-setup.md` and offering the steps on request) and
   >     proceed immediately into Step 3.
   > - **Re-prompt options (`RO`):**
   >   - **`RO-1` Keep-warm launchd agent (`local`, `physical-mac`):** a
   >     per-user LaunchAgent runs `doctor` daily so the recorder never sits
   >     idle for 30 days.
   >   - **`RO-2` Base-image refresh before day 30 (`isolated-vm`):** the user
   >     boots the writable base image, runs `doctor`, and re-saves it at least
   >     every 3 weeks.
   >   - **`RO-3` MDM Restrictions profile (MDM-enrolled Macs or VMs, macOS 15.1+):** the user
   >     uploads a `com.apple.applicationaccess` profile with
   >     `forceBypassScreenCaptureAlert = true` to their own MDM server. macOS
   >     does not accept this key from a manually installed profile.
   >   - **`RO-4` Far-future approval date (`isolated-vm`; usable in any
   >     mode):** in the base image, the user writes a far-future date for the
   >     recorder into replayd's `ScreenCaptureApprovals.plist`. It replaces
   >     `RO-2` for that image.
   > - **Rules:** you **MUST NOT** execute, install, load, write, or upload anything for
   >   an `RO` option; the user chooses and runs it. You **MUST NOT** click
   >   **Allow** on the user's behalf. You **MUST NOT** suggest editing
   >   `TCC.db`. When `doctor`
   >   exits `0`, do not wait for the user's choice before Step 3.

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
     recording to an isolated execution subagent (or `relay-operator` / your VM
     runner for `isolated-vm` macOS guests: compile target `.app` +
     `build_macos_probe.py` probe dylib on host, stage into VM, run
     `record_macos_probe.py record-case` using the pre-installed
     `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app`,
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
   - On `macos`, include explicit desktop **Intentional Design Context** in each
     auditor prompt—stating whether the main window should be active/key or
     intentionally dimmed behind a modal sheet or secondary window, and which
     controls hold keyboard focus during `Tab` / `Shift+Tab` traversal.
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
     referencing a canonical `--scene-screen` traversed by `path_id` and valid
     `--step-index`, attaching `--before-frame`, **`--annotations-json`** with normalized defect
     regions—preferring normalized Accessibility Tree element bounds when
     available, otherwise the `visual-auditor` bounding boxes—and, for `motion`
     defects, `--before-video` + `--before-start`/`--before-end`) **before**
     modifying application code.
   - Fix the defect, record any failed retry (`--status fail`) if tracking
     intermediate retries, and re-run capture + extraction + audit until the
     path passes cleanly.
   - Once verified passing, attach `after` evidence and `1–3` structured
     `--what-changed` bullets (`exploration_map.py record-defect --status fixed ...`),
     writing each bullet as a concise, grammatically complete, plain-language
     sentence using standard UI terminology in **Change-First, Condition-After**
     order (opening with the UI element and concrete visual change, placing any
     triggering condition afterward, and keeping `Verified PASS`, `run-N`,
     `frame_NNNNN.png`, raw enum suffixes like `AccessibilityL`, and source
     symbols out of `--title` / `--what-changed`—putting code details into
     `--fix-summary` and `--changed-files` for the collapsed `Implementation Details`
     disclosure), record the path's `final` entrance snapshot
     (`exploration_map.py record-final`), and mark the path `passed`
     (`exploration_map.py set-path-status --status passed`).
   - Record the passing round telemetry:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py record-round \
       --state "$session_dir/state.json" \
       --wave 1 --round-id round_01 --status pass \
       --duration-sec 95 \
       --audited-frames .auto-refine/runs/round_01/audited/frame_00120.png,.auto-refine/runs/round_01/audited/frame_00245.png
     ```

5. **Bank Each Passed Wave & Refresh Comparison Report**
   - Validate single-root map integrity (`exploration_map.py validate`) and build
     or refresh the offline Before/After comparison report **before**
     pruning raw dumps so all referenced frames and motion clips are safely
     copied into `$session_dir/report/media/`:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/exploration_map.py validate --map "$session_dir/exploration_map.json"
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/build_report.py --session-dir "$session_dir"
     ```
   - Archive verified frames into `audited/` and prune raw PNG dumps (never
     delete `$session_dir/report/` or `$session_dir/exploration_map.json`):
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/archive_wave.py \
       --base-dir "$session_dir" \
       --keep run-1:slices/<case_id>/window_1/frame_00120.png \
       --prune-rounds run-1 \
       --prune-videos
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
