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

Store per-round playtest artifacts under `.auto-refine/runs/<round_id>/` inside
the target repository (and ensure `.auto-refine/` is gitignored) so sandboxed
read-only auditors can read extracted PNG frames reliably.

## Step 1: Establish Stop Condition First

Before inspecting scenarios or planning Round 1, determine how the run stops.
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
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py init-config --config .auto-refine/config.json ...
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py validate-config --config .auto-refine/config.json
     ```
2. **Initialize the run state controller (`state.json`).**
   ```bash
   # Example: rounds mode
   python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py init \
     --state .auto-refine/state.json \
     --config .auto-refine/config.json \
     --mode rounds --rounds 20

   # Example: wall-clock deadline mode (e.g., 07:00 CST -> 06:40 cutoff)
   python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/refine_controller.py init \
     --state .auto-refine/state.json \
     --config .auto-refine/config.json \
     --mode until --until 07:00 --tz Asia/Shanghai --buffer-minutes 20
   ```
3. **Initialize the playtest ledger (`ledger_path`).**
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

For each round inside a wave (`round_dir=".auto-refine/runs/round_01"`):

1. **Automate & Record**
   - Follow [./references/recording-pitfalls.md](./references/recording-pitfalls.md)
     (log stderr to `rec.log`, verify `kill -0 "$REC_PID"` when using a separate
     recorder, flush via `kill -INT` + `wait`, keep `>= 0.7s` settle holds,
     `>= 1.5s` for async web/media, and `>= 0.8s` before teardown).
   - Run `ui_test_command` (paired with `record_command` when configured) from
     `.auto-refine/config.json`.
   - Confirm test exit `0` and non-empty video before extracting frames.

2. **Extract Native Frames & Hybrid Timeline Map**
   - **MUST NOT** resample by wall-clock intervals (`-r fps`). Run:
     ```bash
     python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/extract_frames.py "$round_dir/video.mp4" "$round_dir/frames" \
       --test-log "$round_dir/test.log"
     ```
   - Inspect `$round_dir/frames/frame_map.json` for both **Settled Hold
     Plateaus** (interior frames avoiding transition boundaries) and **3-Frame
     Consecutive Motion Bursts** (`sample_triple`) across active animations.

3. **Audit Strictly via Read-Only Visual Auditor (1 PNG Per Turn)**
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
       --base-dir .auto-refine/runs \
       --keep round_01:frame_00120.png,frame_00245.png \
       --prune-rounds round_01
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
