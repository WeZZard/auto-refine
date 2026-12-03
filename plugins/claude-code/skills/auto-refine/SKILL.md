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

## Step 2: Initialize Project Config, Controller & Ledger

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
3. **Initialize the playtest ledger (`ledger_path`).**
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
     Proactively detect available macOS virtualization (local hypervisors such as
     Tart/UTM/Parallels/VMware/VirtualBuddy/Lume, or `mcp-relay` via read-only
     `relay_probe(scope="host")` and `relay_acquisition_capabilities`). Do NOT use
     `relay_search` to assume `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app`
     is missing (image scanners only catalog `/Applications`). Persist any confirmed
     mode (`local`, `isolated-vm`, `physical-mac`) with `env-config --mode ...`.
   - **Stage B (`CK-2` — Target-Scoped Read-Only Doctor):** Execute inside the
     resolved target environment (local Mac, acquired VM guest, or physical Mac):
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py doctor
     ```
     - **Exit `0` (`ready`)**: Skip Setup completely with zero file writes or installs
       and proceed immediately to Step 3.
     - **Exit `11`/`12`/`13`/`15` (local mode)**: Activate one-time Setup for the
       specific failure only (`install-recorder` with `--remove-legacy-applications`
       when `13`; `request-permission` when `15`), then re-run `doctor`.
     - **Non-zero in `isolated-vm` or `physical-mac`**: Stop before waves and follow
       [./references/macos-vm-setup.md](./references/macos-vm-setup.md).

   > [!IMPORTANT]
   > **Highlight macOS Virtualization UX Traps When Setting Up VMs (`isolated-vm`):**
   > Whenever you set up, guide, migrate to, or troubleshoot a user's macOS
   > virtualization environment (`isolated-vm`) — including right when the user
   > chooses a VM in Stage A (`CK-1`) for the first time or when `doctor`
   > returns non-zero (`11`/`12`/`13`/`14`/`15`) on a VM in Stage B (`CK-2`) —
   > proactively highlight both macOS UX pitfalls so the user is not caught off guard:
   >
   > 1. **Do NOT snapshot right after toggling System Settings (Two-Step Approval Trap):**
   >    Turning `AutoRefineMacRecorder` ON in **System Settings > Privacy & Security > Screen & System Audio Recording**
   >    looks complete, because macOS 15+ waits until the first real capture to
   >    pop up its second dialog (*"requesting to bypass the system private window picker
   >    and directly access your screen and audio"*). Tell the user
   >    explicitly to run `doctor` inside the VM GUI, click **Allow** when that
   >    second dialog appears, and confirm `doctor` exits `0` **before** shutting
   >    down and saving the VM image/snapshot.
   > 2. **Why Frozen VM Images Re-Prompt After 30 Days Even Though Daily Macs Do Not (`vm_image_notice`):**
   >    Users rarely see macOS's 30-day inactivity reminder on their own
   >    daily-driver Mac because regular use keeps advancing the last-used
   >    timestamp. Saving a VM base image or snapshot freezes that timestamp on
   >    disk, so clones booted more than 30 days after baking will pop up that
   >    confirmation dialog again (caught by `doctor` exit `15` /
   >    `system_consent_modal_present`) unless the writable base image is booted
   >    in GUI to click **Allow** and re-saved cleanly, or the VM fleet uses
   >    Apple's MDM `com.apple.applicationaccess` `forceBypassScreenCaptureAlert`
   >    restriction.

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

For each round inside a wave (using `<session_dir>/run-<N>`):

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

4. **Fix, Re-Record & Re-Verify**
   - Fix every genuine visual, layout, contrast, flicker, clipping, or state
     defect before moving on. Record any failed attempt (`--status fail`) if
     tracking intermediate retries so cumulative repair time feeds into
     `avg_round_sec`, then re-run capture + extraction + audit until the round
     passes cleanly.
   - Record the passing round telemetry:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py record-round \
       --state .auto-refine/state.json \
       --wave 1 --round-id round_01 --status pass \
       --duration-sec 95 \
       --audited-frames .auto-refine/runs/round_01/audited/frame_00120.png,.auto-refine/runs/round_01/audited/frame_00245.png
     ```

5. **Bank Each Passed Wave**
   - Archive verified frames into `audited/` and prune raw PNG dumps:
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
       --state .auto-refine/state.json \
       --wave 1 --commit <git_sha> --rounds round_01,round_02,round_03,round_04,round_05
     ```
   - Re-boot target simulators if the full test suite shut them down.

## Step 4: Wrap-Up

1. If a late check uncovers a systemic multi-module gap near cutoff, document
   concrete evidence and affected paths in `playtest-ledger.md` under Deferred
   Architectural Follow-Ups instead of rushing an unstable rewrite.
2. Run `static_check_command` and `full_test_command` after final edits and
   verify a clean VCS working tree.
3. Run `deploy_command` (if configured and a target device is attached).
4. Read `refine_controller.py status --state .auto-refine/state.json` and
   `playtest-ledger.md`, then deliver a concise final report with completion
   timestamp, passed rounds, key fixes, test results, commits, device deploy
   status, and a clickable link to `playtest-ledger.md`.
