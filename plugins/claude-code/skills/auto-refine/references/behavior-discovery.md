# Behavior discovery

Use the source identified in `brief.json`. For a distinct source, work from its locked snapshot and local assets. If the source selection changes, lock it again before continuing. When `self_reference == true`, explore the destination in place.

## 1. Choose how to run the source

Inspect the source's entry points, previews, launch scripts, build configurations and UI tests. Follow test plans and shared setup helpers to find the builds, scenarios and launch options they use. A prototype may have scenario pages and browser tests. An app may have debug, release and custom builds.

When the destination is its own source, follow its configured `ui_test_command` to the relevant tests. For a distinct source, inspect tests from the locked snapshot and keep destination tests for destination exploration and verification. Even an outdated test can suggest a path. Explore the live interface regardless of test coverage.

Within the user's constraints, try the most promising options. Choose the one that gives you the broadest access to relevant behaviors, environments and datasets with real input. Use another mode for paths it skips. For example, a demo might let you load any sample workspace but bypass sign-in.

Prioritize changed paths and carried `pending_items` in `incremental_scope`. Revisit your choice as you uncover new ways to reach a state.

## 2. Discover environment controls

Inspect launch arguments, environment variables, URL parameters, configuration files, platform settings and the interface itself. Check how tests set permissions, feature flags and device conditions. Look for ways to vary appearance, window size, orientation, Dynamic Type, Reduce Motion, locale and connectivity. A control may exist only at launch.

Check when each change takes effect. Try defaults, limits and combinations that may reveal new behavior, such as large text in a narrow window.

## 3. Discover data schemas, datasets and data flow

- **Schemas.** Compare models, test fixtures, stored records and service responses with what the interface accepts and saves. Look for relationships, optional fields, constraints and workspace state that survives a relaunch.
- **Datasets.** Inspect launch options, test fixtures, seed scripts, previews and mock responses. Trace how tests load and reset data to reproduce states such as a pending sync or a failed save. Look for data you can select, load or create that changes the layout, available actions or behavior. Reuse existing loaders.
- **Data flow.** Trace what reads and writes a value during loading, editing, environment changes and recovery. Verify the visible effects with real input, including delayed updates. After renaming a workspace, for example, check the title, the list of recent workspaces and the saved name after relaunch.

Classify inputs by their effect. A launch argument that sets the locale controls the environment. One that loads a sample workspace selects a dataset.

## 4. Discover interaction opportunities

Inspect the accessibility tree, menus, responder chains, event handlers, shortcuts and focus order. Look for controls revealed by keyboard focus, a different environment or a change of dataset. Include actions that become available mid-flow.

Trace the prerequisites and actions in UI tests. Assertions and waits suggest responses to watch for. Try neighboring actions, alternative inputs and intermediate states the tests skip. For example, a test that sets a complete search query can suggest typing one letter at a time and clearing the query with Escape.

## 5. Exercise and observe behaviors

Use `ui-capture` to exercise each interaction opportunity with real input under the relevant environments and datasets. Pass along useful test cases and setup helpers. Capture the starting state, the full transition and the settled result, including delayed responses.

Inspect the evidence for changes in presentation, placement, motion, content, focus and state. For example, clicking **Close** is the action. The inspector sliding right and fading is the behavior. An instant dismissal can produce the same final frame.

Look for newly available interactions and unexpected responses. Follow those paths or ask `ui-capture` for another view of the interaction when the evidence leaves the behavior unclear.

## 6. Build the exploration map

Keep a separate state for each screen, environment and dataset combination. Create nodes before their edges. Record conditions set at launch on the initial state. Connect the permanent virtual `entry` node to each initial state with a `launch` edge. Give each subsequent transition its own edge, including mid-flow changes.

- For `ui_action`, record the action and interaction surface (kind and target).
- For `environment_change`, record the settings that changed and their new values.
- For `dataset_change`, record the new dataset ID.

The report uses the starting frame of a recorded destination interaction to identify the scene, or the settled frame of a path into it. If a recording visits several screens and neither frame shows the scene, use `exploration-map upsert-node --entrance-frame` with the session-relative path of a destination frame that shows it. Keep the node's screen, environment and dataset unchanged.

## 7. Record findings

Keep the exploration map and raw evidence local to the session. The committed per-target baseline carries revisions, intentional differences and unfinished work between sessions.

### Source environment and data

Save findings under the session's `source/` directory as you explore. Omit the schema, datasets and data flow only when there is no domain mock data. For additional paths in the destination, record their conditions on the map and preserve the source findings.

- **`environment.json`** — Record how to launch each configuration used. For each control, include its ID, kind, default, allowed values or range, and how and when to set it.
- **`data_schema.json`** — Describe domain entities and persistent workspace state in JSON Schema Draft 2020-12. Include required and nullable fields, enums, bounds and reusable `$defs`. Exclude transient hover, popover and animation state.
- **`datasets/<id>.json`** — Save a compact, schema-validated dataset per distinct layout or behavior. Cover empty, standard and dense content, long or right-to-left copy, missing optional fields, errors and pending loads where applicable. Use a seed preset for large stores.
- **`data_flow.json`** — Record each `trigger`, `reads`, `writes` and visible effect (`drives_ui`). Use `dataset_load`, `user:<action>`, `env.<control>` or `async:<event>` for the trigger and JSON Pointers for the data involved. Record purely visual changes on the map.

### Observations and expectations

Record the starting state, action and observed response in the language of the interface. Keep selectors, test code and assertions out of observations. If a response differs from a test's expectation, check the build, setup and timing, reproduce the interaction and note the discrepancy separately in the session. Confirm any visible defect against the user's intent and captured evidence.

- **Build quality.** Use `exploration-map set-review` on every in-scope edge. Set `--goal refine` to improve the destination on its own terms. Set `--goal build` or `--goal sync` when the request requires preserving source behavior. Supply a neutral starting condition and action with `--given` and `--when`. In `--expectation`, describe the user’s requested outcome, expected appearance, movement and intentional exceptions. Include relevant platform conventions and approved differences. Keep the first verified destination recording as `initial_capture`.
- **Source fidelity.** For each outcome the user wants carried over, attach the verified source recording as `source_capture` with ordered, session-relative `frames`. Use `exploration-map upsert-behavior` to record one observable Given / When / Then per required source behavior. Include purposeful motion and timing. Keep the evidence for the source and destination distinct. A named visual reference alone adds no behavior to preserve.
- **Mixed requests.** A sync may also ask for new destination features. Give those changes their own quality requirements. Add a source behavior only for the parts that must carry over.

## 8. Apply findings to the destination

Use the user’s exact instructions, design intent, named references and official platform guidelines to define success. Inspect the destination’s code as needed to understand intended states, keyboard focus, layout and motion. Share observable requirements with the judges. Keep implementation details private.

For refinement, use the existing product’s behavior to find opportunities and reproduce problems. Its current behavior can contain defects. Verify the requested improvements under the relevant conditions.

For building or syncing from a source, identify the behavior to preserve from observed interactions, environment controls and data flow. Treat stories and documentation as supplementary. Translate platform conventions and prototype shortcuts into suitable product behavior. Preserve purposeful feedback and access to actions and information. Record intentional destination differences in `divergences` and include the rationale in the relevant review expectations.

For an incremental sync, compare changed source paths, watched destination paths and the destination OS version with the committed baseline. Suggest useful destination improvements for the source. Follow repository conventions when scaffolding. Check for launch arguments, seed scripts, debug menus or preview stores before adding debug-only hooks. Verify launch with the relevant datasets and environments before Step 3.
