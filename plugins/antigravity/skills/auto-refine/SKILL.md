---
name: auto-refine
description: >-
  Convert an HTML prototype or wireframe into a native application, synchronize prototype edits into an existing app, or run autonomous multi-round visual and interactive UI refinement bounded by observed behavior completion, a target round count, or a wall-clock deadline. Locks source artifacts, resolves official versioned platform design guidelines, records real-input video, observes behaviors blindly, dispatches read-only visual auditors, fixes defects, and checkpoints waves with full regression tests.
---

# Auto Refine

Act as builder, maintainer, and custodian of the target application—translating prototypes or wireframes into native apps, synchronizing prototype changes, or polishing an existing app through recorded real-input playtesting, blind behavior comparison, and frame-level visual QA.

Resolve `SKILL_SCRIPTS` to the `scripts/` directory adjacent to this `SKILL.md` file (for example, `SKILL_SCRIPTS="/path/to/auto-refine/skills/auto-refine/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

Store per-session artifacts under `.auto-refine/runs/<session_id>/` inside the target repository (and ensure `.auto-refine/` is gitignored). Run each `(task-name, product-name, platform)` tuple (e.g., `ios`, `ipados`, `macos`) in an isolated `auto-refine` instance with its own `<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/` directory holding `state.json`, `brief.json`, optional `behaviors.json`, `exploration_map.json`, and `run-1/`, `run-2/`, ....

## Step 1: Understand User Intent, Internal Brief & Stop Condition

Read the user's request in their own words (for example: *"I have an HTML wireframe. I want to build a macOS app based on this"*, *"I changed the wireframe. Bring the app up to date"*, or *"Here is my app. Keep refining it"*). Follow [./references/prototype-conversion.md](./references/prototype-conversion.md):

- **Never** ask the user to name "Product A" or "Product B" and **never** expose the internal brief schema in conversation; speak in the user's own terms (*"your wireframe"*, *"your prototype"*, *"your app"*).
- **MUST NOT** ask the user to review or confirm exploration paths; discover and prioritize them autonomously in Step 2.
- Infer every internal brief slot (`source_kind`, `source_path`, verbatim `instructions`, `named_references`, target `platform` + `version` + `ui_technology`, target project path, and previous session when syncing) from the user's message and workspace, asking once (using `ask_question` when available) only for missing facts that cannot be determined reliably (including the stop boundary if none was given):
  1. **Fixed Round Count (`rounds`)** — Run at least `N` passing rounds (e.g., `10`, `20`, `30`), and when observed source behaviors are tracked in `behaviors.json`, continue until every observed behavior is `implemented`.
  2. **Wall-Clock Deadline (`until`)** — Run until a local clock time and timezone (e.g., `07:00 Asia/Shanghai`), reserving a wrap-up buffer (default `20` min). If the cutoff arrives before all observed behaviors are implemented, stop cleanly, commit verified work, and report the session `incomplete` with the missing behaviors listed.
  3. **Hybrid (`hybrid`)** — Complete at least `N` rounds and all observed behaviors (or keep refining until the wall-clock cutoff).
  - Use `refine_controller.py extend --session-dir "$session_dir" [--until ... | --hours ... | --add-rounds ...]` whenever the user extends an active session without losing recorded rounds or waves.

## Step 2: Lock Source, Resolve Guidelines, Run Preflight, Observe Behaviors & Bootstrap App

1. **Bootstrap session state, internal brief (`brief.json`) & locked source (`product-a/`).**
   - When an app project already exists, create or validate `.auto-refine/config.json` per [./references/project-config-schema.md](./references/project-config-schema.md) via `refine_controller.py init-config` / `validate-config`, then run `bootstrap-session` (passing `--source-path`, `--source-kind`, `--source-label`, repeatable verbatim `--instruction`, `--target-version`, `--ui-technology`, and optional `--previous-session-dir` so `brief.json` is written and the source artifact is copied and SHA-256-locked into `$session_dir/product-a/`):

     ```bash
     python3 $SKILL_SCRIPTS/refine_controller.py bootstrap-session \
       --config .auto-refine/config.json --task "<task-name>" \
       --mode rounds --rounds 20 [--source-path <path> --source-kind html_wireframe] \
       [--instruction "<verbatim user quote>"] [--target-version "<ver>" --ui-technology "<tech>"]
     ```

   - When **no app project exists yet** (building from a prototype from scratch), freeze the session deadline and lock the source immediately at intake via `refine_controller.py bootstrap-session --allow-pending-config --product "<AppName>" --platform "<platform>" ...`, then populate `.auto-refine/config.json` via `init-config` right after scaffolding the project in substep 5.
   - Always keep the user's instructions **word for word** in `brief.json` and in `playtest-ledger.md`—never paraphrase them into agent-invented summaries. All inspections and captures of a separate source artifact MUST read the locked copy under `$session_dir/product-a/`.
2. **Search & Save Official Versioned Platform Design Guidelines.**
   - Dynamically search the platform vendor's official documentation for the exact `(platform, version, ui_technology)` target (e.g., macOS 27 Liquid Glass vs. macOS 26, or macOS HIG + Mac Catalyst docs for Mac Catalyst; reuse matching pages cached under `.auto-refine/guidelines/`).
   - Persist retrieved official pages with URL, retrieval timestamp, version, and SHA-256 via `python3 $SKILL_SCRIPTS/session_brief.py save-guideline ...`, and gather any `named_references` example images under `$session_dir/references/` with source attributions.
3. **Run the `preflight` skill (Fail-Closed Capability & Environment Gate).**
   - Confirm both the source artifact (when distinct) and the target app platform have a working real-input driver and synchronized recorder (`session_brief.py check-capabilities`). If either side cannot be driven and recorded, **tell the user and stop the process immediately**.
4. **Operate Source & Record Observed Behaviors (`behaviors.json`) [Prototype Conversion & Sync].**
   - Follow [./references/prototype-conversion.md](./references/prototype-conversion.md) Section 5: operate the locked source with real input (HTML via `node $SKILL_SCRIPTS/web_capture/html_capture.mjs` in `inventory`, `static`, and `interaction` modes; non-HTML via `ui-capture`), read the recording, and record every observed behavior (plus behaviors stated explicitly in the prototype document) in `Given` / `When` / `Then` user-visible plain language with `--source-frames` (or `--document-ref`) provenance via `interaction_pairs.py init-behaviors` and `upsert-behavior`.
   - When syncing an edited prototype against a prior session, run `interaction_pairs.py sync-diff` so unchanged scenarios keep their `implemented` verdicts, edited/new behaviors reopen as `pending`, and prior app-only `divergences` are preserved.
5. **Build Target App From Scratch (When No App Exists Yet).**
   - Follow [./references/prototype-conversion.md](./references/prototype-conversion.md) Section 6: create the native project and build every screen from the locked source, verbatim instructions, saved vendor guidelines, named references, and optional `data-*` native hints, including DEBUG-only fixture data mirroring the prototype and scenario launch flags (e.g., `-AutoRefineScenario <id>`, appearance, window size, Reduce Motion). Smoke-verify every scenario launches cleanly, then write `.auto-refine/config.json` and `state.json`.
6. **Autonomously Discover Exploration Paths (`exploration_map.json`) & Initialize Ledger.**
   - Follow [./references/exploration-path-discovery.md](./references/exploration-path-discovery.md) and [./references/comparison-report.md](./references/comparison-report.md).
   - Initialize `$session_dir/exploration_map.json` at the single `--root-screen`, inspect the live Accessibility Tree (including macOS keyboard-ergonomics paths `Cmd+,`, `Cmd+W`, `Esc`, `Return`, `Space`, `Tab`/`Shift+Tab`, and arrow keys), attach `interaction_pair` metadata on paired steps (and log unbuilt source interactions via `interaction_pairs.py upsert-unmatched`), run `exploration_map.py validate`, and initialize `playtest-ledger.md` per [./references/ledger-template.md](./references/ledger-template.md).

## Step 3: Gated Wave Loop

Organize runs into waves (default `5` distinct rounds per wave, escalating from core flows and unimplemented behaviors to edge/empty/error states, viewport/orientation shifts, keyboard ergonomics, and media types). Gate each wave via `refine_controller.py check --for-wave` (and gate each round without `--for-wave` whenever `estimated_additional_rounds <= 2`):

```bash
python3 $SKILL_SCRIPTS/refine_controller.py check --session-dir "$session_dir" --for-wave
```

- **Exit `0` (`continue`)**: Execute up to `recommended_wave_size` rounds, binding each `<session_dir>/run-<N>` to an active `path_id`.
- **Exit `10` (`wrap_up`)**: Stop starting rounds and jump to **Step 4: Wrap-Up**.

1. **Delegate Execution & Capture via Closed-Lifecycle Host Subagent (`ui-capture` skill).**
   - Follow [./references/recording-pitfalls.md](./references/recording-pitfalls.md), [./references/continuity-probe.md](./references/continuity-probe.md), and [./references/work-queue.md](./references/work-queue.md).
   - **Closed Resource Lifecycle Rule:** Keep VM, Simulator, and device execution inside one ephemeral lifecycle-owning host subagent per capture run (for example `relay-operator` for guest VMs, `gui-operator` for local desktop GUI sessions, `browser` for web apps, or an isolated general subagent for local iOS Simulator runs) executing the `ui-capture` skill. That subagent MUST acquire any VM lease, desktop session, or `work_queue.py` slot at start, release/finish it unconditionally (`try / finally`) before exiting, confirm `run_manifest.json` and `cases/<case_id>/{video.mp4,recording_meta.json,test.log,probe.jsonl,input_events.jsonl}`, and pass `verify_capture_integrity.py` (`check-inputs` and `check-stale`).
   - Never write an ad-hoc capture driver that bypasses `ui-capture`. Do not audit or bank any case that used a non-text `accessibility` test input or failed with `hardware_input_unavailable` or `capture_stale`.
2. **Deterministically Slice Native Frames & Plan Audit Jobs.**
   - **MUST NOT** resample by wall-clock intervals (`-r fps`) or apply hardcoded pixel-diff anomaly thresholds.
   - Run `prepare_audit_jobs.py --rebase-only --run-dir "$run_dir"` (when sliced on an external `exclusive` worker) or `prepare_audit_jobs.py --run-dir "$run_dir"` (or `extract_frames.py <video.mp4> <out_dir>` when analyzing a standalone single-video VFR/CFR capture).
   - On the first capture of a `path_id`, save its initial baseline via `exploration_map.py record-baseline` (attaching `--source-frame` when a source prototype frame exists).
3. **Run Read-Only Subagents (`behavior-observer`, `behavior-judge`, `visual-auditor` — 1 PNG Per Turn).**
   - **Paired sessions (`product_a.self_reference == false`):** Do **not** infer expected motion from the app's source code before judging (use app source code only to locate defects after judges report them). Run `pair_audit_jobs.py prepare --session-dir "$session_dir" --source-captures "$session_dir/product-a/captures" --app-run-dir "$run_dir"`, dispatch the blind `behavior-observer` subagent using the opaque `observe_app_prompt` path from `pair_audit_plan.json` (`pair_jobs/observer/obs_<hash>/observe_app_prompt.md`, seeing ONLY `app_*` frames and opaque `obs_NN` trigger tokens), record its observation via `interaction_pairs.py record-app-observation`, re-run `pair_audit_jobs.py prepare` to emit the gated judge prompts (`pair_jobs/judges/<job_id>/judge_{1,2}_prompt.md`), dispatch **two independent** read-only `behavior-judge` subagents, and reconcile via `pair_audit_jobs.py reconcile --judge1-json ... --judge2-json ...` (routing `exit 14` `capture_mismatch` back to capture rather than marking `missing`, and running `judge_tiebreaker_prompt.md` at most once on split `exit 11`):
- Assemble `behavior-observer` and `behavior-judge` once per session via `define_subagent` using [./references/behavior-observer-prompt.md](./references/behavior-observer-prompt.md) and [./references/behavior-judge-prompt.md](./references/behavior-judge-prompt.md), disabling write, MCP, and nested subagent tools via the host's exposed `define_subagent` parameters (`EnableWriteTools` / `enable_write_tools: false`, `EnableMCPTools` / `enable_mcp_tools: false`, `EnableSubagentTools` / `enable_subagent_tools: false`).
- Resolve `Model` from `auditor_model` in `.auto-refine/config.json` only when non-null and valid among Antigravity's exposed `invoke_subagent` model choices (ignoring foreign overrides like `opus` or unsupported slugs; default `pro`; Antigravity's `invoke_subagent` has no separate reasoning-effort parameter, so ignore `auditor_reasoning_effort`) and apply it to every evaluator call: invoke a fresh `behavior-observer` via `invoke_subagent` with the inlined contents of `observe_app_prompt.md`, then invoke two independent fresh `behavior-judge` subagents via `invoke_subagent` with the inlined contents of `judge_1_prompt.md` and `judge_2_prompt.md` (and one fresh `behavior-judge` with `judge_tiebreaker_prompt.md` on split `exit 11`), instructing each to ignore inherited workspace rules (`AGENTS.md`) and clean up finished subagents via `manage_subagents(Action="kill", ConversationIds=[...])`.
   - **App-only refinement sessions (`self_reference == true`):** Inspect target UI source code per job in `audit_plan.json` to infer visual states and motion continuity invariants (including explicit macOS desktop active/key vs. dimmed window state and keyboard focus targets), and dispatch read-only blind `visual-auditor` instances (never passing target source code to the auditor):
- Assemble `visual-auditor` once per session via `define_subagent` using [./references/visual-auditor-prompt.md](./references/visual-auditor-prompt.md), disabling write, MCP, and nested subagent tools via the host's exposed `define_subagent` parameters (`EnableWriteTools` / `enable_write_tools: false`, `EnableMCPTools` / `enable_mcp_tools: false`, `EnableSubagentTools` / `enable_subagent_tools: false`), then invoke it via `invoke_subagent` (resolving `Model` from `auditor_model` in `.auto-refine/config.json` only when non-null and valid among Antigravity's exposed `invoke_subagent` model choices, ignoring foreign overrides like `opus` or unsupported slugs; default `pro`; Antigravity's `invoke_subagent` has no separate reasoning-effort parameter, so ignore `auditor_reasoning_effort`).
- Up to 2–3 `visual-auditor` instances MAY run in parallel when auditing batch-recorded scenarios or independent focus ranges within a round.
- Pass explicit **Intentional Design Context** in every auditor prompt so deliberate platform or layout behaviors are never misflagged.
- Require the auditor to inspect **strictly one PNG per turn** via `read_file`, ignore inherited workspace rules (`AGENTS.md`), and return exact frame filenames, `PASS`/`FAIL`, `FRAME MISMATCH` alerts, and pixel evidence.
- After collecting each batch or wave of verdicts, terminate completed `visual-auditor` instances with `manage_subagents(Action="kill", ConversationIds=[...])` so finished subagents do not accumulate over multi-hour sessions.
4. **Capture Before Evidence, Fix, Re-Record & Capture After Evidence.**
   - Follow [./references/comparison-report.md](./references/comparison-report.md) Section 1: **before** editing code, record each confirmed defect or missing behavior via `exploration_map.py record-defect --status open --round-id <round_id>` (attaching `--source-frame` when comparing against a prototype, plus `--before-frame`, `--annotations-json`, and `--before-video`/`--before-start`/`--before-end` for `motion`).
   - Fix, re-record, and re-judge until passing (and when an app-only fix intentionally differs from a prototype, record it via `interaction_pairs.py record-divergence` so future syncs preserve it and list it for prototype back-porting).
   - Record verified `after` evidence via `record-defect --status fixed` with `1–3` plain-language `--what-changed` bullets in **Change-First, Condition-After** order, then call `record-final`, `set-path-status --status passed`, and `refine_controller.py record-round`.
5. **Bank Each Passed Wave & Refresh Comparison Report.**
   - Validate the single-root map and rebuild the offline report **before** pruning:

     ```bash
     python3 $SKILL_SCRIPTS/exploration_map.py validate --map "$session_dir/exploration_map.json"
     python3 $SKILL_SCRIPTS/build_report.py --session-dir "$session_dir"
     ```

   - Archive verified frames and prune raw dumps via `archive_wave.py`, update `playtest-ledger.md`, run `static_check_command` and `full_test_command` (in the external `exclusive` worker or via `work_queue.py` `test` queue), commit, land on shared branches through `work_queue.py run --merge-target`, record the wave via `refine_controller.py record-wave`, and re-run `preflight` if a capture fails with `failed bootstatus precheck`.

## Step 4: Wrap-Up

1. Near cutoff, document late systemic multi-module gaps in `playtest-ledger.md` under Deferred Architectural Follow-Ups and mark unresolved defects/paths `deferred` in `exploration_map.json`. If the deadline stopped the session before all observed behaviors in `behaviors.json` were implemented, preserve their `pending`/`missing`/`unresolved` status so the session reports itself `incomplete` with every remaining behavior listed.
2. Run `static_check_command` and `full_test_command` and confirm a clean VCS working tree.
3. Run `deploy_command` if configured and a target device is attached.
4. Finalize the **100% offline comparison report** and collect consolidated status JSON:

   ```bash
   python3 $SKILL_SCRIPTS/refine_controller.py finalize-session --session-dir "$session_dir"
   ```

   Read `playtest-ledger.md` and deliver a concise final report in the user's own terms containing the completion timestamp, behavior completion status (`complete` vs. `incomplete` + any missing behaviors and two-judge agreement rate), exploration path coverage, fixed issues summary, app-only prototype back-port items (if any), test results, commits, deploy status, the **direct session streaming URL** (`/runs/<session_id>/`), the **Project Sessions Hub URL** (`/`), and clickable links to `"$session_dir/report/index.html"`, `"$session_dir/report/summary.md"`, and `playtest-ledger.md`.
