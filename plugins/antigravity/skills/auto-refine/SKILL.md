---
name: auto-refine
description: >-
  Synchronize an interactive prototype into a product (creating the product if absent) or run autonomous multi-round visual and interactive UI refinement on an existing product bounded by observed behavior completion, a target round count, or a wall-clock deadline. Locks source snapshots, tracks committed per-target VCS baselines, extracts environment controls, data schemas, datasets, and data flow, records real-input video, evaluates blindly, fixes defects, and checkpoints waves with regression tests.
---

# Auto Refine

Resolve `SKILL_SCRIPTS` to the `scripts/` directory adjacent to this `SKILL.md` file (for example, `SKILL_SCRIPTS="/path/to/auto-refine/skills/auto-refine/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

Store per-session artifacts under `<product_root>/.auto-refine/runs/<session_id>/` (gitignored, indexed by `manifest.json`) and store committed per-target baselines under `<product_root>/.auto-refine/baselines/<target>-<platform>.json` (un-ignored in `.auto-refine/.gitignore`). Isolate every run under `.auto-refine/runs/<task-name>-<product-name>-<platform>-<YYYYMMDD>T<HHMMSS><tz>/`, holding `manifest.json`, `state.json`, `brief.json`, `exploration_map.json` (which stores both the state graph and embedded edge behaviors), `defects.json`, optional `source/{environment.json,data_schema.json,datasets/,data_flow.json}`, and `run-1/`, `run-2/`, ....

## Step 1: Understand User Intent, Internal Brief & Stop Condition

Read the user's request in their own words (for example: *"I have a prototype. Build a macOS app from it"*, *"I updated the prototype. Sync the app"*, or *"Keep refining this app"*). Follow [./references/prototype-conversion.md](./references/prototype-conversion.md):

- **Never** expose raw internal schema field names (`source`, `destination`, `self_reference`) in conversation; speak in the user's own terms (*"your prototype"*, *"your app"*).
- **MUST NOT** ask the user to review or confirm exploration graphs; discover states and edges autonomously in Step 2.
- Fill `brief.json` using only the two clean schemas — **Prototype** (`{"kind": "prototype", "paths": [...]}`) and **Product** (`{"kind": "product", "name", "project_path", "target", "platform", optional "version"}`), using `{"kind": "product", "self_reference": true}` for product refinement. Pick the driver (**Web / Playwright**, **macOS / cua-driver**, or **iOS/iPadOS / Simulator**) through natural-language understanding without runtime or UI-technology enums. Ask once (using `ask_question` when available) only for genuinely ambiguous targets or a missing stop boundary:
  1. **Fixed Round Count (`rounds`)** — Run at least `N` passing rounds, and when `exploration_map.json` tracks prototype edge behaviors, continue until every behavior in scope is `implemented` and zero defects remain `open`.
  2. **Wall-Clock Deadline (`until`)** — Run until a local clock time and timezone, reserving a wrap-up buffer (default `20` min). If the cutoff arrives early, stop cleanly, commit verified work, bank the baseline with self-contained `pending_items`, and report `incomplete`.
  3. **Hybrid (`hybrid`)** — Complete at least `N` rounds and all behaviors in scope (or continue refining until the wall-clock cutoff).
  - Use `autorefine.py session extend --session-dir "$session_dir" [--until ... | --hours ... | --add-rounds ...]` to extend an active session without losing rounds or waves.

## Step 2: Lock Source, Diff Baseline, Resolve Guidelines, Run Preflight & Study Prototype

1. **Bootstrap session state, `brief.json`, `manifest.json` & locked source (`source/`).**
   - When a product project exists, ensure `.auto-refine/config.json` per [./references/project-config-schema.md](./references/project-config-schema.md) via `autorefine.py session init-config` / `validate-config`, then run `autorefine.py session bootstrap` (passing repeatable `--source-path`, `--source-kind prototype|product`, `--target`, `--project-path`, repeatable verbatim `--instruction`, and optional `--target-version`):

     ```bash
     python3 $SKILL_SCRIPTS/autorefine.py session bootstrap \
       --config .auto-refine/config.json --task "<task-name>" \
       --product "<AppName>" --target "<TargetName>" --platform "<Platform>" \
       --mode rounds --rounds 20 [--source-path <path> --source-kind prototype] \
       [--instruction "<verbatim user quote>"] [--target-version "<ver>"]
     ```

   - When **no product project exists yet**, freeze the deadline and lock the prototype immediately via `autorefine.py session bootstrap --allow-pending-config ...`, then run `init-config` right after scaffolding the project.
   - `session bootstrap` automatically locks `source.paths` into `$session_dir/source/snapshots/<sha256[:16]>/` (indexed by `source/lock_manifest.json`), seeds `exploration_map.json` v3 with the permanent virtual `entry` node, initializes `defects.json`, writes `manifest.json`, and checks `<product_root>/.auto-refine/baselines/<target>-<platform>.json` via path-scoped `git diff` to compute `incremental_scope`.
   - Always keep user instructions **word for word** in `brief.json`; all prototype inspections MUST read the locked snapshot under `$session_dir/source/`.
2. **Search & Save Official Versioned Platform Design Guidelines.**
   - Search the platform vendor's official documentation for `(platform, version)` (reusing cached pages under `.auto-refine/guidelines/`) and save via `autorefine.py session save-guideline ...`, plus any `named_references` images under `$session_dir/references/`.
3. **Run the `preflight` skill.**
   - Verify source and destination capture readiness and execution-host setup via `preflight`; if a required driver or recorder is unavailable, **stop immediately and report the blocker**.
4. **Study Locked Prototype & Record Edge Behaviors in `exploration_map.json` [Job 1: Prototype -> Product].**
   - Follow [./references/prototype-conversion.md](./references/prototype-conversion.md) Section 4: operate the locked prototype with real input (HTML via `node $SKILL_SCRIPTS/web_capture/html_capture.mjs`; native via `ui-capture`) and author `<session_dir>/source/{environment.json,data_schema.json,datasets/<id>.json,data_flow.json}` using the six identification criteria (Environment Controls, Data Schema, Datasets, Data Flow, Screen Behaviors, Interactive Opportunities).
   - Seed explored state nodes `(screen, environment, dataset_id)` and typed edges (`launch`, `ui_action`, `environment_change`, `dataset_change`) from virtual `entry` in `exploration_map.json`, then record plain-language `Given / When / Then` behaviors directly on those edges for this run's incremental scope (plus carried `pending_items`) via `autorefine.py exploration-map upsert-behavior`.
5. **Build Product From Scratch or Discover Existing Mock-Data Loader.**
   - Follow [./references/prototype-conversion.md](./references/prototype-conversion.md) Section 5: on an existing product, discover and reuse existing mock-data loaders before adding `#if DEBUG` hooks; when building from scratch, scaffold the project matching repository conventions or verbatim instructions, wire lightweight dataset/environment hooks, smoke-verify launches, and run `autorefine.py session init-config`.
6. **Discover Interactive Opportunities (`exploration_map.json`) & Refresh `manifest.json`.**
   - Follow [./references/exploration-path-discovery.md](./references/exploration-path-discovery.md): inspect the Accessibility Tree + menu bar, responder chain / event handlers, desktop keyboard ergonomics (`Cmd+,`, `Cmd+W`, `Esc`, `Return`, `Space`, `Tab`/`Shift+Tab`, arrow keys), and runtime environment/dataset triggers. Validate with `autorefine.py exploration-map validate` and initialize `playtest-ledger.md` per [./references/ledger-template.md](./references/ledger-template.md).

## Step 3: Gated Wave Loop

Organize runs into waves (default `5` distinct rounds per wave, escalating from core flows and unimplemented behaviors to edge/empty/dense/error datasets, environment sweeps, and keyboard ergonomics). Gate each wave via `autorefine.py session check --for-wave` (and gate each round without `--for-wave` when `estimated_additional_rounds <= 2`):

```bash
python3 $SKILL_SCRIPTS/autorefine.py session check --session-dir "$session_dir" --for-wave
```

- **Exit `0` (`continue`)**: Execute up to `recommended_wave_size` rounds, binding each `<session_dir>/run-<N>` to an active `edge_id`.
- **Exit `10` (`wrap_up`)**: Stop starting rounds and jump to **Step 4: Wrap-Up**.

1. **Delegate Execution & Capture via Closed-Lifecycle Host Subagent (`ui-capture` skill).**
   - Follow [./references/recording-pitfalls.md](./references/recording-pitfalls.md), [./references/continuity-probe.md](./references/continuity-probe.md), and [./references/work-queue.md](./references/work-queue.md).
   - **Closed Resource Lifecycle Rule:** Keep VM, Simulator, and device execution inside one ephemeral lifecycle-owning host subagent per capture run executing `ui-capture`. Acquire any VM lease, desktop session, or `autorefine.py work-queue` slot at start, release unconditionally (`try / finally`), confirm `run_manifest.json` and `cases/<case_id>/{video.mp4,recording_meta.json,test.log,probe.jsonl,input_events.jsonl}`, and pass `autorefine.py capture` (`check-inputs` and `check-stale`). Never bypass `ui-capture` or use non-text `accessibility` clicks (`AXPress`).
2. **Deterministically Slice Native Frames & Record Initial Edge Captures.**
   - **MUST NOT** resample by wall-clock intervals (`-r fps`) or apply hardcoded pixel-diff anomaly thresholds.
   - Run `autorefine.py capture slice --rebase-only --run-dir "$run_dir"` (or `--run-dir "$run_dir"` locally). On the first verified capture of an edge, attach `initial_capture` (and `source_capture` in Job 1) via `autorefine.py exploration-map record-capture`.
3. **Run Blind Evaluator Subagents (`behavior-observer`, `behavior-judge`, `visual-auditor` — 1 PNG Per Turn).**
   - **Job 1 (`source.kind == "prototype"`):** Do **not** infer expected motion from destination source code before judging. Run `autorefine.py audit prepare --session-dir "$session_dir" --source-captures "$session_dir/source/captures" --app-run-dir "$run_dir"`, dispatch blind `behavior-observer` on `observe_app_prompt`, record via `autorefine.py exploration-map record-app-observation`, re-run `autorefine.py audit prepare`, dispatch **two independent** blind `behavior-judge` subagents (echoing `evidence_revision` in each verdict JSON), and reconcile via `autorefine.py audit reconcile --judge1-json ... --judge2-json ...` (`exit 14` recaptures on `capture_mismatch`; `exit 11` runs at most one blind tiebreaker):
- Assemble `behavior-observer` and `behavior-judge` once per session via `define_subagent` using [./references/behavior-observer-prompt.md](./references/behavior-observer-prompt.md) and [./references/behavior-judge-prompt.md](./references/behavior-judge-prompt.md), disabling write, MCP, and nested subagent tools via the host's exposed `define_subagent` parameters (`EnableWriteTools` / `enable_write_tools: false`, `EnableMCPTools` / `enable_mcp_tools: false`, `EnableSubagentTools` / `enable_subagent_tools: false`).
- Resolve `Model` from `auditor_model` in `.auto-refine/config.json` only when non-null and valid among Antigravity's exposed `invoke_subagent` model choices (ignoring foreign overrides like `opus` or unsupported slugs; default `pro`; Antigravity's `invoke_subagent` has no separate reasoning-effort parameter, so ignore `auditor_reasoning_effort`) and apply it to every evaluator call: invoke a fresh `behavior-observer` via `invoke_subagent` with the inlined contents of `observe_app_prompt.md`, then invoke two independent fresh `behavior-judge` subagents via `invoke_subagent` with the inlined contents of `judge_1_prompt.md` and `judge_2_prompt.md` (and one fresh `behavior-judge` with `judge_tiebreaker_prompt.md` on split `exit 11`), instructing each to ignore inherited workspace rules (`AGENTS.md`) and clean up finished subagents via `manage_subagents(Action="kill", ConversationIds=[...])`.
   - **Job 2 (`self_reference == true`):** Inspect target UI source code per job in `audit_plan.json` to infer visual states and motion continuity invariants, and dispatch blind `visual-auditor` subagents (never passing source code to the auditor):
- Assemble `visual-auditor` once per session via `define_subagent` using [./references/visual-auditor-prompt.md](./references/visual-auditor-prompt.md), disabling write, MCP, and nested subagent tools via the host's exposed `define_subagent` parameters (`EnableWriteTools` / `enable_write_tools: false`, `EnableMCPTools` / `enable_mcp_tools: false`, `EnableSubagentTools` / `enable_subagent_tools: false`), then invoke it via `invoke_subagent` (resolving `Model` from `auditor_model` in `.auto-refine/config.json` only when non-null and valid among Antigravity's exposed `invoke_subagent` model choices, ignoring foreign overrides like `opus` or unsupported slugs; default `pro`; Antigravity's `invoke_subagent` has no separate reasoning-effort parameter, so ignore `auditor_reasoning_effort`).
- Up to 2–3 `visual-auditor` instances MAY run in parallel when auditing batch-recorded scenarios or independent focus ranges within a round.
- Pass explicit **Intentional Design Context** in every auditor prompt so deliberate platform or layout behaviors are never misflagged.
- Require the auditor to inspect **strictly one PNG per turn** via `read_file`, ignore inherited workspace rules (`AGENTS.md`), and return exact frame filenames, `PASS`/`FAIL`, `FRAME MISMATCH` alerts, and pixel evidence.
- After collecting each batch or wave of verdicts, terminate completed `visual-auditor` instances with `manage_subagents(Action="kill", ConversationIds=[...])` so finished subagents do not accumulate over multi-hour sessions.
4. **Record Defects (`defects.json`), Fix, Re-Record & Verify.**
   - Follow [./references/comparison-report.md](./references/comparison-report.md) Section 1: **before** editing code, record each confirmed defect or missing behavior via `autorefine.py defects record --session-dir "$session_dir" --status open --round-id <round_id>` referencing `--node-ids`, `--edge-ids`, `--behavior-ids`, `--source-frame`, `--before-frame`, `--before-annotations-json`, and motion clip timestamps when applicable.
   - Fix, re-record, and re-judge until passing. Record intentional product-only improvements via `autorefine.py session record-divergence --baseline <baseline.json> ...`.
   - Record verified `after` evidence via `autorefine.py defects record --status fixed` with `1–3` plain-language `--what-changed` bullets, attach `final_capture` and `set-edge-status --status passed` in `exploration_map.json`, and call `autorefine.py session record-round --edge-id <edge_id>`.
5. **Bank Each Passed Wave & Refresh Comparison Report.**
   - Validate the v3 state graph and rebuild the offline report **before** pruning:

     ```bash
     python3 $SKILL_SCRIPTS/autorefine.py exploration-map validate --session-dir "$session_dir"
     python3 $SKILL_SCRIPTS/autorefine.py report build --session-dir "$session_dir"
     ```

   - Update `playtest-ledger.md`, run `static_check_command` and `full_test_command` (in the isolated external worker or via `autorefine.py work-queue` `test` queue), commit, land through `autorefine.py work-queue run --merge-target`, record the wave via `autorefine.py session record-wave`, and refresh the committed baseline via `autorefine.py session bank-baseline`.

## Step 4: Wrap-Up

1. Near cutoff, document late systemic follow-ups in `playtest-ledger.md` and mark unresolved defects/edges `deferred`. If the deadline stops the session with unfinished behaviors or open defects, preserve their status so `session finalize` banks self-contained `pending_items` into the committed baseline and reports `incomplete`.
2. Run `static_check_command` and `full_test_command`, commit verified changes (including `<product_root>/.auto-refine/baselines/<target>-<platform>.json`), and confirm a clean working tree.
3. Run `deploy_command` if configured and a target device is attached.
4. Finalize the offline report, bank the baseline, refresh `manifest.json`, and start/reuse the streaming hub:

   ```bash
   python3 $SKILL_SCRIPTS/autorefine.py session finalize --session-dir "$session_dir"
   ```

   Deliver a concise final report in the user's own terms with completion status, behavior coverage and judge agreement rate, state-graph coverage, fixed issues summary, back-port divergences (if any), test results, commits, deploy status, the direct session URL (`/runs/<session_id>/`), Hub URL (`/`), and clickable links to `"$session_dir/report/index.html"`, the generation `report.summary_md` path returned by `session finalize`, and `playtest-ledger.md`.
