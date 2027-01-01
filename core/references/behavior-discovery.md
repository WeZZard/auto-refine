# Behavior discovery

Use the source identified in `brief.json`. For a distinct source, work from its locked snapshot and local assets. If the source selection changes, lock it again before continuing. When `self_reference == true`, explore the destination in place.

Do sections 1–4 once during source discovery. Collect metadata without live input. Save `source/metadata.json` with the source identity, entry points, launch modes, reset helpers, fixture and environment references, available tests and potential interactions. Reuse it throughout the session. Prepare the runnable baseline before starting section 5 on each new iteration.

## 1. Choose how to run the source

Inspect the source's entry points, previews, launch scripts, build configurations and UI tests. Follow test plans and shared setup helpers to find the builds, scenarios and launch options they use. A prototype may have scenario pages and browser tests. An app may have debug, release and custom builds.

When the destination is its own source, follow its configured `ui_test_command` to the relevant tests. For a distinct source, inspect tests from the locked snapshot and keep destination tests for destination exploration and verification. Even an outdated test can suggest a path. Keep unanswered questions for the live pass.

Identify the most promising options within the user’s constraints. Choose the one that gives you the broadest access to relevant behaviors, environments and datasets with real input. Note alternatives for paths it skips. For example, a demo might let you load any sample workspace but bypass sign-in.

Prioritize changed paths and carried `pending_items` in `incremental_scope`. Revisit your choice as you uncover new ways to reach a state.

## 2. Discover environment controls

Inspect launch arguments, environment variables, URL parameters, configuration files, platform settings and UI definitions. Check how tests set permissions, feature flags and device conditions. Look for ways to vary appearance, window size, orientation, Dynamic Type, Reduce Motion, locale and connectivity. A control may exist only at launch.

Identify when each change takes effect. Flag defaults, limits and combinations that may reveal new behavior, such as large text in a narrow window.

## 3. Discover data schemas, datasets and data flow

- **Schemas.** Compare models, test fixtures, stored records and service responses with what the interface accepts and saves. Look for relationships, optional fields, constraints and workspace state that survives a relaunch.
- **Datasets.** Inspect launch options, test fixtures, seed scripts, previews and mock responses. Trace how tests load and reset data to reproduce states such as a pending sync or a failed save. Look for data you can select, load or create that changes the layout, available actions or behavior. Reuse existing loaders.
- **Data flow.** Trace what reads and writes a value during loading, editing, environment changes and recovery. List expected visible effects to check with real input later, including delayed updates. After renaming a workspace, for example, check the title, the list of recent workspaces and the saved name after relaunch.

Classify inputs by their effect. A launch argument that sets the locale controls the environment. One that loads a sample workspace selects a dataset.

## 4. Discover interaction opportunities

Inspect declarations of accessible controls, menus, responder chains, event handlers, shortcuts and focus order. Look for controls revealed by keyboard focus, a different environment or a change of dataset. Include actions that become available mid-flow.

Trace the prerequisites and actions in UI tests. Assertions and waits suggest responses to watch for. List neighboring actions, alternative inputs and intermediate states the tests skip. For example, a test that sets a complete search query can suggest typing one letter at a time and clearing the query with Escape.

## 5. Discover Behaviors on the prepared baseline

Use `ui-capture` to exercise each interaction opportunity with real input under the relevant environments and datasets. Pass along useful test cases and setup helpers. Capture the starting state, the full transition and the settled result, including delayed responses.

Inspect the evidence for changes in presentation, placement, motion, content, focus and state. For example, clicking **Close** is the action. The inspector sliding right and fading is the behavior. An instant dismissal can produce the same final frame.

Look for newly available interactions and unexpected responses. Follow those paths or ask `ui-capture` for another view of the interaction when the evidence leaves the behavior unclear.

## 6. Build the exploration map

Keep a separate state for each screen, environment and dataset combination. Create nodes before their edges. Describe conditions set at launch on the initial state. Connect the permanent virtual `entry` node to each initial state with a `launch` edge. Give each subsequent transition its own edge, including mid-flow changes.

- For `ui_action`, save the action and interaction surface (kind and target).
- For `environment_change`, save the settings that changed and their new values.
- For `dataset_change`, save the new dataset ID.

The report uses the starting frame of a captured destination interaction to identify the scene, or the settled frame of a path into it. If a capture visits several screens and neither frame shows the scene, use `exploration-map upsert-node --entrance-frame` with the session-relative path of a destination frame that shows it. Keep the node's screen, environment and dataset unchanged.

## 7. Save findings

Keep the exploration map and raw evidence local to the session. The committed per-target baseline carries revisions, intentional differences and unfinished work between sessions.

### Source environment and data

Save findings under the session's `source/` directory as you explore. Omit the schema, datasets and data flow only when there is no domain mock data. For additional paths in the destination, save their conditions on the map and preserve the source findings.

- **`environment.json`** — Describe how to launch each configuration used. For each control, include its ID, kind, default, allowed values or range, and how and when to set it.
- **`data_schema.json`** — Describe domain entities and persistent workspace state in JSON Schema Draft 2020-12. Include required and nullable fields, enums, bounds and reusable `$defs`. Exclude transient hover, popover and animation state.
- **`datasets/<id>.json`** — Save a compact, schema-validated dataset per distinct layout or behavior. Cover empty, standard and dense content, long or right-to-left copy, missing optional fields, errors and pending loads where applicable. Use a seed preset for large stores.
- **`data_flow.json`** — Describe each `trigger`, `reads`, `writes` and visible effect (`drives_ui`). Use `dataset_load`, `user:<action>`, `env.<control>` or `async:<event>` for the trigger and JSON Pointers for the data involved. Describe purely visual changes on the map.

### Observations and expectations

Describe the starting state, action and observed response in the language of the interface. Keep selectors, test code and assertions out of observations. If a response differs from a test's expectation, check the build, setup and timing, reproduce the interaction and note the discrepancy separately in the session. Confirm any visible defect against the user's intent and captured evidence.

- **Build quality.** Use `exploration-map set-review` on every in-scope edge. Set `--goal refine` to improve the destination on its own terms. Set `--goal build` or `--goal sync` when the request requires preserving source behavior. Supply a neutral starting condition and action with `--given` and `--when`. In `--expectation`, describe the user’s requested outcome, expected appearance, movement and intentional exceptions. Include relevant platform conventions and approved differences. Keep the first verified destination capture as `initial_capture`.
- **Source fidelity.** For each outcome the user wants carried over, attach the verified source capture as `source_capture` with ordered, session-relative `frames`. Use `exploration-map upsert-behavior` to describe one observable Given / When / Then per required source behavior. Include purposeful motion and timing. Keep the evidence for the source and destination distinct. A named visual reference alone adds no behavior to preserve.
- **Mixed requests.** A sync may also ask for new destination features. Give those changes their own quality requirements. Add a source behavior only for the parts that must carry over.

## 8. Apply findings to the destination

Use the user’s exact instructions, design intent, named references and official platform guidelines to define success. Inspect the destination’s code as needed to understand intended states, keyboard focus, layout and motion. Share observable requirements with the judges. Keep implementation details private.

For refinement, use the existing product’s behavior to find opportunities and reproduce problems. Its current behavior can contain defects. Verify the requested improvements under the relevant conditions.

For building or syncing from a source, identify the behavior to preserve from observed interactions, environment controls and data flow. Treat stories and documentation as supplementary. Translate platform conventions and prototype shortcuts into suitable product behavior. Preserve purposeful feedback and access to actions and information. Describe intentional destination differences in `divergences` and include the rationale in the relevant review expectations.

For an incremental sync, compare changed source paths, watched destination paths and the destination OS version with the committed baseline. Suggest useful destination improvements for the source. Follow repository conventions when scaffolding. Check for launch arguments, seed scripts, debug menus or preview stores before adding debug-only hooks. Verify launch with the relevant datasets and environments when preparing the baseline and after integration.

## 9. Dispatch and integration

Save each confirmed user journey immediately with its stable lowercase ID. Use real edge IDs in traversal order. A launch used only to reach Entry is setup. Include a launch that has its own review. Adjacent steps must connect, including environment and dataset. Include every in-scope non-setup edge. Cycles and shared prefixes belong at every position where they occur. Use distinct edges when prerequisites change the expected response. Put history-dependent inputs in the journey itself. `inspect-journey` returns the shortest known `setup` from Entry to the first step. Confirm its equivalence before proceeding.

Examples below use `ar` for `python3 <skill>/scripts/autorefine.py`. Supply `--session-dir "$session_dir"` on every command.

```sh
ar exploration-map upsert-journey --session-dir "$session_dir" --journey-id find --title "Find a note" --edge-ids type_query,choose_result
ar exploration-map upsert-journey --session-dir "$session_dir" --journey-id edit --title "Edit a note" --edge-ids type_query,choose_result,edit_note,save_note
ar exploration-map validate --session-dir "$session_dir"
ar exploration-map list-journeys --session-dir "$session_dir" --unclaimed --limit 50
ar exploration-map inspect-journey --session-dir "$session_dir" --journey-id find
ar exploration-map list-tasks --session-dir "$session_dir"
```

Check `valid` and resolve all `uncovered_edge_ids`. Keep confirmed paths and evidence across iterations. Save a small resumable discovery cursor in `source/discovery.json` with `iteration` (one plus the number of verified rounds), `phase` (`discovering` or `discovered`), last explored state and remaining leads. Update it as exploration proceeds. Resume the matching iteration at its cursor. Mark discovery complete after validation. Reuse this pass for all builds in the iteration. Reopen it next iteration to find missing opportunities. Run `session refresh-manifest` when source files change.

### Choose an assignment

The registry in `exploration_map.json` holds only active tasks. A task has `task_id`, `agent_name`, `agent_id`, `claim_id`, `last_activity`, `worktree_path`, the starting `base_oid` when Git has a commit, and `journeys`. Each included journey carries its ID, requirement fingerprint and counts at assignment. A fingerprint guards against stale edits to that journey. Unrelated additions leave claims valid.

- `implementation_iterations` counts accepted decisions, including a justified unchanged result.
- `evaluation_iterations` counts completely judged attempts on distinct builds, including failures. Bad captures and missing votes earn nothing.
- `verified_iterations` counts those attempts where every step passed. Only whole-build success advances the session.

Use `--offset` and `--limit` on stable lists. When claiming, repeatedly take the first available page as the queue shrinks. Inspect individual journeys for prerequisites, evidence and past outcomes. Consider risk, novelty, failures and the cost of understanding the affected code. Give changes shared across paths one implementation owner. Keep each task small enough for a fresh agent to understand and test completely. If a journey is large, give it a dedicated owner who can stage edits and return unfinished work. A high iteration count alone never proves adequacy.

### Assign a checkout before editing

**Use separate worktrees for simultaneous edits and take turns in a shared worktree.** One writer can handle many journeys. Read-only review and UI input do not claim code worktrees. Keep [UI execution resources](./execution-host.md) separate from code ownership.

- Choose the coordinator's checkout before setup. Reuse an exclusive one. If the user or another agent is editing it, provision a separate checkout from an agreed commit. A clean Git status alone cannot prove that a person has stopped editing.
- For independent writers, use the host’s worktree support. Where the host permits local provisioning, `git worktree add -b "$branch" "$worker_dir" "$base"` creates a linked worktree from the destination’s current commit. Use a unique branch and directory. Preserve local edits and establish the intended base first. A linked checkout starts from committed files.
- With one checkout, omit `--worktree`. Finish each handoff before starting the next writer. Use this fallback for projects without Git. Keep the coordinator's session directory and commands in the destination. Limit the writer to its assigned checkout, including private build outputs. Git itself cannot prevent writes to another folder.
- Give the worker permission to start only after the claim succeeds. Subfolders and symlinks to one checkout share a single writer slot. A rejection leaves those journeys unassigned. Wait for the handoff or retry with another worktree.

```sh
ar exploration-map claim-task --session-dir "$session_dir" --task-id t1 --agent-name Search --agent-id "$agent" --journey-ids find,edit --worktree "$worker_dir"
ar exploration-map touch-task --session-dir "$session_dir" --task-id t1 --claim-id "$claim" --agent-id "$agent"
ar exploration-map submit-task --session-dir "$session_dir" --task-id t1 --claim-id "$claim" --agent-id "$agent" --results-json "$session_dir/results-t1.json"
```

Use the returned `claim_id` as `$claim`. Confirm the returned `worktree_path` and `base_oid` before editing. In a separate worktree commit the tested changes and leave it clean. Stop the writer before submitting. The coordinator checks the work and keeps the returned `result_oid` for integration. A serial handoff in the destination can retain reviewed local edits. A result object maps journey IDs to decisions. Include changed files, dependencies and checks where useful for integration.

```json
{
  "find": {"outcome": "changed", "summary": "Arrow keys now move focus through results.", "files": ["Search.swift"]},
  "edit": {"outcome": "unchanged", "summary": "The existing save handler already persists the selected note on return."}
}
```

Only accepted assignments advance counts. An exact retry is safe. Omitted journeys become available again. Before releasing, reassigning or recovering an assignment, confirm the old writer has stopped and preserve unfinished changes. Use `release-task` with the same task, claim and agent IDs to return all work. To replace a worker, repeat `claim-task` with the same task and journey IDs, new agent, chosen worktree and `--replace-claim "$claim"`. A stale worker cannot submit. Use `session check --stale-after SECONDS` only when all writers meeting the threshold have stopped. Elapsed time alone cannot establish a safe handoff. Keep live ownership with `touch-task`.

### Integrate and evaluate

When all journeys have decisions and no task is active, use `inspect-journey` to recover pending results, integrate the accepted revisions in dependency order, resolve file conflicts and produce one runnable build. Retain each worker commit until its changes are safely integrated. Release only clean, idle worktrees owned by the session. Never force removal. Run `ar exploration-map attach-build --session-dir "$session_dir" --build-id b01`. Use a distinct ID for each replacement. Follow [Auto Refine](../SKILL.md) to observe and judge each ordered step using `--build-id b01 --journey-id find --step 1` and so on. Inspect results with `inspect-journey`. After a failed evaluation, repair the affected journeys. Keep unaffected implementation decisions and obtain fresh evidence on the entire replacement. Only verified builds earn rounds. Deadline finalization preserves partial evidence and releases outstanding assignments.
