---
name: auto-refine
description: >-
  Build or sync an app from an interactive prototype, or refine an existing app through autonomous rounds of visual and interactive UI review. Discover behaviors in the source, then test and refine the destination according to the requested behavior coverage, round count and deadline. Lock source snapshots, track per-target VCS baselines, extract environment controls, data schemas, datasets and data flow, capture real-input video, evaluate blindly, fix defects and checkpoint waves with regression tests.
---

# Auto Refine

Use the absolute path of the `scripts/` directory beside the `SKILL.md` Pi loaded for `auto-refine` as `$SKILL_SCRIPTS`. Keep `.auto-refine/` paths relative to the target repository root. If Pi's shell resolves `python3` to an older version, use the Python 3.15 interpreter explicitly.

If Pi has no subagent tool, run each delegated assignment in a fresh `pi --print --no-session` process. Apply the assignment's tool and context restrictions at launch.

Use `python3 "$SKILL_SCRIPTS/autorefine.py" --help` to list installed command groups. Append `--help` to a group or command for its arguments, examples and results.

## Step 1. Understand the goal and stop condition

- Identify the **source**, the prototype or app you explore to discover behaviors. Collect all paths for a prototype. Keep named visual references separate from the source.
- Identify the **destination**, the product you build, sync or refine. Save its name, project path, build target, platform and optional OS version. When refining an app against itself, the app is both source and destination (`self_reference == true`).
- Speak in the user's terms, such as “your prototype” and “your app”. Keep internal field names in the session files. Preserve instructions word for word in `brief.json`.
- Infer the source and destination platforms separately from the request and project. Auto Refine supports apps for iOS, iPadOS and macOS, plus web apps and HTML prototypes in the browser. If the source or destination remains ambiguous or the stop condition is missing, ask the user once before the first round. Use the host's built-in question tool when available, otherwise ask in chat. Discover the exploration graph autonomously. Never ask the user to approve it.
- For `rounds`, complete at least the requested number of passing rounds and continue until every required quality check passes, all required source behaviors are implemented and no defects remain open. For `until`, use the requested local time and time zone with a wrap-up reserve. For `hybrid`, pursue the round and coverage goals up to the cutoff. Use `session extend` for an extension. To resume, check `session status` and the Quality Assurance Ledger.

## Step 2. Prepare the session and collect source metadata

**Use separate worktrees for simultaneous edits and take turns in a shared worktree.** Apply this to the user, the coordinator and every agent, including repairs. Before writing anything, reuse the destination checkout only if the host assigned it exclusively or the user handed it over. Otherwise use a separate session worktree from the agreed base. Preserve all local changes. If no exclusive checkout is available, pause editing. Read-only observers and judges need no worktree.

1. **Start or resume the project.** Use `session validate-config` for an existing `.auto-refine/config.json`. Use `session init-config` to create one with the project's design principles, test commands and optional recorder, checks and deployment settings. Keep project-specific settings separate from host preferences. Use distinct ledger paths for parallel targets.
2. **Lock and index evidence.** Run `session bootstrap` with the stop policy and exact instructions. Supply all local paths for a distinct source, adding `--source-kind product` if it is an app. Omit source paths when the destination is its own source. If scaffolding is still pending, use `--allow-pending-config` to lock the source and deadline immediately, then initialize the configuration after scaffolding. Keep the returned `session_dir` and `run_dir`. Keep evidence and the manifest in the destination workspace under the ignored `.auto-refine/runs/<session_id>/`. Commit the per-target baseline at `.auto-refine/baselines/<target>-<platform>.json`.
3. **Prepare the environment.** Retrieve the vendor's official design guidelines for the destination platform and version, reusing matching cached pages. Save them with `session save-guideline` and store named reference images under the session's `references/`. Run `preflight` for the destination and any distinct source. Require real input for every interaction and synchronized video for app runs.
4. **Discover the source once per session.** Assemble metadata only. Inspect the selected source, configuration, assets, schemas, fixtures, entry points and tests. Save launch, seed, reset and input options, helper locations and potential interactions in `source/metadata.json` and the [source files](./references/behavior-discovery.md). A test suggests what to try. Only a live observation establishes a behavior. Save unfinished leads separately. Resume from this metadata for the same source selection. Initialize the [Quality Assurance Ledger](./references/ledger-template.md) at the configured `ledger_path` and run `session refresh-manifest`.

## Step 3. Repeat refinement iterations

One round is earned by verifying a whole integrated build. A journey is an ordered path through the accumulating exploration map. One iteration can cover thousands of journeys, many UI runs and several replacement builds. Use the map as the work list. Never choose a single edge to stand for a round. The coordinator owns the session files, map, task registry, integration and progress checks.

### Check progress and recover

Run `session check --session-dir "$session_dir" --for-wave` before starting more work and at expensive boundaries. On `wrap_up` go to Step 4. On `continue` use `session status`, `exploration-map list-tasks` and the [journey tools](./references/behavior-discovery.md#9-dispatch-and-integration) to recover active work. Resume an interrupted discovery, assignment, build, evidence review or repair in place. A vacant registry can mean that a build awaits review. Match each live claim to its agent and worktree before resuming. Stop the old writer before any handoff. Recover any verified milestone missing its checkpoint before starting another iteration. Estimate time using whole rounds.

### Prepare the baseline

For each new iteration, start from the session metadata and the latest integrated destination. Prepare a reproducible baseline for live discovery. For a distinct source, launch its locked web assets or build and launch the selected native target. For self-refinement use the current product. Build or update a runnable destination scaffold as needed, complete any pending config and check launch, driver readiness, permissions, account, fixtures, environment and reset. Prove that Entry can be restored with the same observable state. Keep this runnable baseline separate from the version-control checkpoint saved after verification.

### Discover Behaviors

Use **UI Capture** (`ui-capture`) in one discovery pass per iteration. Give it the prepared baseline, launch settings, starting state, dataset, applicable tests and real input. A pass may need many interactions and capture runs. Follow newly revealed opportunities, empty and dense states, errors, loading, resizing, orientation, appearance, keyboard focus, connectivity and reduced motion where applicable. Auto Refine interprets verified evidence and [adds journeys](./references/behavior-discovery.md#6-build-the-exploration-map) to the same map. Preserve stable IDs, prior paths, counts and evidence. Save `source/discovery.json` as described in the guide. Continue unfinished discovery on resume. Validate topology, review requirements and coverage before dispatch.

### Dispatch journeys

Dispatch means assigning explored journeys to tasks. Page through `exploration-map list-journeys --unclaimed`. Inspect just the relevant journeys, counters, previous judgments and open defects. Prioritize new and failing journeys, then changed or lightly evaluated paths. Cover every journey this iteration. Aim for high-quality decisions within the available context and attention. Split work before reasoning, edits, evidence and tests compete for space. Group related paths where they share implementation. Assign each shared change to one owner and order dependent tasks. Claim each batch for a named agent with its real ID. Use fresh contexts for successive batches.

### Implement and integrate

Run independent implementation subagents in parallel within host capacity. Before allowing edits, use `exploration-map claim-task --worktree "$worker_dir"` for each separate Git worktree. If only the destination is available, omit `--worktree` and hand it to one writer at a time. The coordinator must also wait to edit that checkout. Enforce the returned `worktree_path` with host permissions. Give each worker only its journeys, pertinent evidence, requirements, dependencies and checks. Keep the registry and map with the coordinator.

After the worker stops, verify its tested changes or justification for leaving the implementation unchanged. Submit accepted results by claim. Reassign omitted journeys and stale work. Follow the [checkout and handoff rules](./references/behavior-discovery.md#9-dispatch-and-integration).

Once all journeys have decisions and writers have handed back their worktrees, the coordinator integrates the accepted revisions in dependency order, resolves conflicts, runs the project build command via the [local test queue](./references/execution-host.md) and verifies launch. Fix integration errors before attaching a build. Use `exploration-map attach-build` with a unique ID for the runnable revision, and keep its binary, assets and configuration stable through evaluation. Save the revision and build location in the ledger. The returned round ID groups all attempts, including repairs.

### Reduce by observing and judging the integrated build

**Observe Build Results.** Use **UI Capture** (`ui-capture`) again, this time on the integrated destination. Execution agents exercise every journey, including unchanged ones. Restore Entry and replay the setup and journey inputs in order. Confirm the starting state against `inspect-journey` before grading the steps. Preserve distinct evidence for each occurrence, including shared prefixes and repeated edges. Use one UI serially by default. Only parallelize live input on independent instances of this same build with proven isolation of focus, data, accounts, clipboard, services and reset. For a costly retry use a checkpoint only with demonstrated equivalent history and state, and valid prior evidence on this build. Otherwise replay from Entry. A failed reset, traversal or capture needs a retry before judging. Independent reviewers can work concurrently on validated evidence.

1. Delegate each run to an execution subagent under the [execution host and queue rules](./references/execution-host.md). Give it the destination's `ui_test_command` and relevant helpers. It owns its leases, driver and capture resources through cleanup. Require the exact run path, input and test logs, ordered frames, run manifest, video and timing for native runs, and probe log when instrumented. Reject failed real input, probe identity or freshness checks. Use `autorefine.py capture slice` for local iOS, iPadOS and macOS runs. For worker-sliced runs use `--rebase-only` on the exact local extraction. Browser runs use browser evidence. Never resample by wall clock or judge by a hardcoded pixel threshold.
2. Preserve the first verified destination evidence on each edge as `initial_capture` using `exploration-map record-capture`. Keep discovery's `source_capture` separate. Preserve raw evidence under unique paths per build, journey, step and attempt.
3. **Prepare each occurrence.** Run `audit prepare --session-dir "$session_dir" --build-id "$build" --journey-id "$journey" --step "$step"` with a one-based position and verified `--app-run-dir` or `--app-captures`. Supply `--source-captures` if comparison frames are absent on the edge. Use the returned `jobs_root` for this case. Recover missing comparison evidence from the locked source.
4. **Blind observation.** For `awaiting_app_observation` give a separate reviewer only the [observer role](./references/observer-prompt.md) and the returned `observe_app_prompt.md`. Keep source evidence, requirements, design context, environment, test code, assertions and expected outcomes private. Use `observer_trigger_map` to match each response. Save its description and staged paths with `exploration-map record-app-observation`, passing the same session, build, journey and step, `--then-app`, `--app-frames` and either `--behavior-id` for a required source behavior or `--edge-id` for a destination-only review. Repeat `audit prepare` with the same arguments.
5. **Judge.** For `ready_for_judges` give two independent reviewers the [judge role](./references/judge-prompt.md). Give one `judge_1_prompt.md` and the other `judge_2_prompt.md`. Both assess interaction, appearance and motion against the user's requirements. For each required source behavior request a separate fidelity verdict explaining any platform or product-stage adaptation.
6. **Reconcile.** Run `audit reconcile --session-dir "$session_dir" --jobs-dir "$jobs_root"` with both JSON results for each `--item-id` in `checks` and each `--behavior-id` in `verdicts`. Keep each exact `evidence_revision`. On exit 11 give a fresh tiebreaker the judge role, `judge_tiebreaker_prompt.md` and disputed ID. Resubmit both original votes unchanged with its decision. On exit 14 recapture on the same build and obtain a fresh observation. Leave ungraded items open.

### Reviewer requirements

- Use a fresh, isolated, read-only subagent for each assignment. Enforce these restrictions with the host's available permission controls.
- For every reviewer, choose the highest-tier premium model available to subagents. If the host lets you set reasoning effort for that model, choose the highest supported level.
- Use the most capable built-in image-reading tool available. Inspect one PNG per turn at full detail in the supplied order.
- Give each reviewer the full text of its role and job prompts and access only to the assigned evidence. Keep other assignments, prior judgments and inherited workspace instructions out of its context.
- Release each subagent after collecting its result.

### Repair, verify and checkpoint

- Before editing, open each confirmed defect or missing behavior with `defects record`. Link the round, wave, nodes, edges and behaviors. Include a destination before frame, marked regions and a plain-language description. Supply matching source evidence when available. For motion, include a freeze-frame and video clip boundaries on both sides of the fix.
- A fully judged failure counts as an evaluation. Assign affected journeys for repair from the failing integrated revision under the same worktree rule, integrate a replacement with a new build ID, then observe and evaluate **every journey** again. Keep the same iteration and discovery pass. After verifying a fix, update the same defect ID with after evidence, fix summary, changed files and one to three sentences describing visible changes. Preserve intentional differences with `session record-divergence`.
- Each successful case automatically binds its accepted frames. A round counts once when all integrated journeys pass on the same build, every quality check passes, every required behavior is implemented and no defect is open. Use `session check` to recover progress after interruptions. Never synthesize a pass from submissions or a single edge.
- Run `exploration-map validate` and `report build` before pruning media. Check the published report and update the ledger. Run static checks and regression tests, commit verified work and land through the target branch's merge queue. Use `session record-wave` with the earned round ID and commit, then `session bank-baseline`. Return to the progress check. On continuation prepare a fresh baseline and look for overlooked paths even if every previous journey passed.

## Step 4. Wrap up

1. List deferred follow-ups in the ledger. At a deadline, stop assigning work, stop outstanding writers, collect completed submissions and preserve pending checks, unfinished journeys and open defects. Finalization releases outstanding claims and preserves partial evidence without awarding a round. Report incomplete work plainly.
2. Run the final static checks and full regression suite. Commit verified changes to the destination and run the configured deployment when the target device is attached.
3. Use `session finalize` to validate the map, publish the offline report, bank the baseline and start or reuse the report hub. Include the refreshed baseline in version control and confirm a clean working tree. Release only idle, clean task worktrees created for this session after preserving the changes and evidence. Leave user worktrees intact.
4. Report completion, quality findings, applicable source coverage, judge agreement, state coverage, fixes, back-port suggestions, tests, commits and deployment in the user's terms. Include the direct session and hub URLs when available. Link to `report/index.html`, the generation's `report.summary_md` path returned by finalization and the Quality Assurance Ledger.
