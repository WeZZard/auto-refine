---
name: auto-refine
description: >-
  Build or sync an app from an interactive prototype, or refine an existing app through autonomous rounds of visual and interactive UI review. Discover behaviors in the source, then test and refine the destination according to the requested behavior coverage, round count and deadline. Lock source snapshots, track per-target VCS baselines, extract environment controls, data schemas, datasets and data flow, record real-input video, evaluate blindly, fix defects and checkpoint waves with regression tests.
---

# Auto Refine

{{SCRIPT_ROOT_NOTE}}

Use `python3 "{{SCRIPT_PREFIX}}/autorefine.py" --help` to list installed command groups. Append `--help` to a group or command for its arguments, examples and results.

## Step 1. Understand the goal and stop condition

- Identify the **source**, the prototype or app you explore to discover behaviors. Collect all paths for a prototype. Keep named visual references separate from the source.
- Identify the **destination**, the product you build, sync or refine. Record its name, project path, build target, platform and optional OS version. When refining an app against itself, the app is both source and destination (`self_reference == true`).
- Speak in the user's terms, such as “your prototype” and “your app”. Keep internal field names in the session files. Preserve instructions word for word in `brief.json`.
- Infer the source and destination platforms from the request and project. Ask once {{ASK_USER_NOTE}} only when the source or destination is genuinely ambiguous or the stop boundary is missing. Discover the exploration graph autonomously. Never ask the user to approve it.
- For `rounds`, complete at least the requested number of passing rounds and continue until all in-scope prototype behaviors are implemented and no defects remain open. For `until`, use the requested local time and time zone with a wrap-up reserve. For `hybrid`, pursue the round and coverage goals up to the cutoff. Use `session extend` for an extension and `session status` plus the playtest ledger to resume.

## Step 2. Prepare the session and discover behaviors

1. **Start or resume the project.** Use `session validate-config` for an existing `.auto-refine/config.json`. Use `session init-config` to create one with the project's design principles, test commands and optional recorder, checks, deployment and reviewer settings. Keep project-specific settings separate from host preferences. Use distinct ledger paths for parallel targets.
2. **Lock and index evidence.** Run `session bootstrap` with the stop policy and exact instructions. Supply all local paths for a distinct source, adding `--source-kind product` if it is an app. Omit source paths when the destination is its own source. If scaffolding is still pending, use `--allow-pending-config` to lock the source and deadline immediately, then initialize the configuration after scaffolding. Keep the returned `session_dir` and `run_dir`. Keep evidence and the manifest in the destination workspace under the ignored `.auto-refine/runs/<session_id>/`. Commit the per-target baseline at `.auto-refine/baselines/<target>-<platform>.json`.
3. **Prepare the environment.** Retrieve the vendor's official design guidelines for the destination platform and version, reusing matching cached pages. Save them with `session save-guideline` and store named reference images under the session's `references/`. Run `preflight` for the destination and any distinct source. Require real input for every interaction and synchronized recording for app runs.
4. **Discover and map behaviors.** Follow the [behavior discovery guide](./references/behavior-discovery.md). Choose what to explore and give `ui-capture` the session directory, source configuration, starting state, environment, dataset and intended interaction. Inspect the evidence, add each transition to the map and follow newly revealed paths.
5. **Prepare the destination for verification.** Apply the findings using section 8 of the guide. Explore any additional behaviors in the destination. Run `exploration-map validate` to check that every state is reachable from `entry`. Run `session refresh-manifest` and initialize the [playtest ledger](./references/ledger-template.md).

## Step 3. Run and verify waves

Start with core flows and missing behaviors. Expand to empty, dense, error and loading states, then resizing, appearance, orientation, connectivity, Reduce Motion and keyboard navigation where applicable.

Use `session check --for-wave` before each wave. When `estimated_additional_rounds` is two or fewer, check again before each round without `--for-wave`. On `continue`, run at most `recommended_wave_size` distinct rounds. On `wrap_up`, go to Step 4. Start each round with `session start-round` and link its run to the active edge.

1. **Delegate each capture to one host subagent.** Follow the [execution host and queue rules](./references/execution-host.md). Have the subagent use `ui-capture` and own every lease, driver session and recorder through cleanup. Require the exact run path, manifest, video, recording metadata, input log, test log and probe log when instrumented. Reject failed input or freshness checks. Never bypass real input with accessibility presses.
2. **Preserve the first evidence.** Use `autorefine.py capture slice` for local native video. For a run sliced on a worker, use `--rebase-only` on its exact local extraction path. Never resample by wall clock or judge anomalies by a hardcoded pixel threshold. On each edge, use `exploration-map record-capture` to save the first verified destination recording as `initial_capture`. Preserve it and any `source_capture` from discovery across retries.
3. **Evaluate blindly, one PNG per turn.**
   - **Job 1 (`source.kind == "prototype"`):** Use the ordered source frames to identify expected motion. Do not infer it from the destination's code. Run `audit prepare`, give the blind observer only its opaque `observe_app_prompt` and destination frames (`app_*`), then use `exploration-map record-app-observation`. Prepare again to generate judge prompts for the current evidence. Dispatch two independent judges. Each verdict must echo its exact `evidence_revision`. Use `audit reconcile` for each behavior. Recapture on `capture_mismatch` (exit 14). On a split (exit 11), dispatch at most one fresh blind tiebreaker.
{{PAIRED_DISPATCH_BLOCK}}
   - **Job 2 (`self_reference == true`):** For each job in `audit_plan.json`, inspect the destination's code to identify expected visual states and motion invariants. Give blind visual auditors the expectations and staged images. Never provide source code to the auditors.
{{AUDITOR_DISPATCH_BLOCK}}
4. **Record Defects and verify fixes.**
   - Before editing, use `defects record` to open each confirmed defect or missing behavior. Link the round, wave and affected nodes, edges and behaviors. Save a before frame from the destination, marked regions and a note describing what is visible. Include the matching frame from a distinct source when available. For motion, save a freeze-frame and the video with clip boundaries on each side of the fix.
   - Fix, recapture and repeat blind evaluation. Only after verification, update the same defect ID with after evidence, the fix summary, changed files and one to three plain-language sentences describing visible changes. Start each sentence with the UI element and end it with a period. Preserve intentional improvements unique to the destination with `session record-divergence`.
   - Attach the verified destination recording as `final_capture`, mark the edge passed only after its behaviors and defects are resolved, and use `session record-round` to save the outcome, audited frames and linked defects.
5. **Checkpoint the wave.** Run `exploration-map validate` and `report build` before pruning any media. Check the published report, then update the ledger. Run the configured static checks and regression suite, commit verified work and land it through the target branch's merge queue. Record the wave and commit with `session record-wave`, then update the target baseline with `session bank-baseline`.

## Step 4. Wrap up

1. Record deferred follow-ups in the ledger. At a deadline, preserve unfinished behaviors and open defects for the next session. Report incomplete work plainly.
2. Run the final static checks and full regression suite. Commit verified changes to the destination and run the configured deployment when the target device is attached.
3. Use `session finalize` to validate the map, publish the offline report, bank the baseline and start or reuse the report hub. Include the refreshed baseline in version control and confirm a clean working tree.
4. Report completion, behavior coverage, judge agreement, state coverage, fixes, back-port suggestions, tests, commits and deployment in the user's terms. Include the direct session and hub URLs when available. Link to `report/index.html`, the generation's `report.summary_md` path returned by finalization and the playtest ledger.
