# Behavior discovery

Inspect the current state, exercise a path, observe the response and record the transition. Expand to newly reachable actions, environments and datasets as you go.

## 1. Determine the discovery scope

Use the locked prototype and its local assets when provided. If the source selection changes, lock it again before continuing. For app-only refinement, use the app itself as the reference.

Prioritize changed paths and carried `pending_items` in `incremental_scope`. Keep the exploration map and raw evidence local to the session. The committed per-target baseline carries revisions, intentional differences and unfinished work between sessions.

Use the session's `source/` directory for the reference interface's environment and data. When exploring additional app paths during a sync, preserve the prototype artifacts and record the app's conditions on the map.

## 2. Identify environment controls

Record each control's ID, kind (switch, slider, option or parameter), allowed values or range, and default in the session's `source/environment.json`. Include applicable platform controls such as appearance, window size, orientation, Dynamic Type, Reduce Motion, locale and connectivity. Test defaults, then boundaries, then pairs of controls that interact.

## 3. Discover data schemas, datasets and data flow

Inspect fixtures, store defaults, preview data and mock handlers. Reuse existing mock-data loaders. Write the following under `source/` unless there is no domain mock data.

- **Schema.** Describe domain entities and persistent workspace state in `data_schema.json` using JSON Schema Draft 2020-12. Cover required and nullable fields, enums, bounds and reusable `$defs`. Exclude transient hover, popover and animation state.
- **Datasets.** Save one compact `datasets/<id>.json` per distinct layout or behavior. Cover empty, standard, dense, long or right-to-left copy, missing optional fields, errors and pending loads. Validate each dataset against the schema. Use a seed preset for large stores.
- **Data flow.** In `data_flow.json`, describe each `trigger`, `reads`, `writes` and visible effect (`drives_ui`). Use `dataset_load`, `user:<action>`, `env.<control>` or `async:<event>` for the trigger and JSON Pointers for the data involved. Verify loading, editing, environment changes and recovery with real input. Record purely visual changes on the map.

## 4. Discover interaction opportunities

Inspect the accessibility tree, menus, responder chains, event handlers, shortcuts and focus order. Look for controls revealed by keyboard focus, a different environment or a change of dataset. Include actions that become available mid-flow.

## 5. Exercise and observe behaviors

Use `html_capture.mjs` with the session lock for HTML prototypes and `ui-capture` for native interfaces and app runs. Drive each path with real input. Capture the starting state, the full transition and the settled result, including delayed responses.

Watch what appears, moves or disappears. Check placement, copy, focus and state. For example, clicking **Close** is the action. The inspector sliding right and fading is the behavior. An instant dismissal can produce the same final frame.

## 6. Build the exploration map

Keep a separate state for each screen, environment and dataset combination. Create nodes before their edges. Connect the permanent virtual `entry` node to the initial state with a `launch` edge. Give each subsequent transition its own edge, including mid-flow changes.

- For `ui_action`, record the action and interaction surface (kind and target).
- For `environment_change`, record the settings that changed and their new values.
- For `dataset_change`, record the new dataset ID.

## 7. Record observations and expectations

Describe what happened in the language of the interface. Keep selectors and implementation details out of observations.

- **Prototype expectations.** For each in-scope behavior observed in the prototype, use `exploration-map upsert-behavior` to attach one Given / When / Then statement to its edge. Describe a single observable outcome and supply ordered source frames.
- **App observations.** Keep the first verified app recording as `initial_capture`. Never use app frames as prototype evidence or create prototype expectations from the app's current behavior.

## 8. Apply findings to the product

### When syncing from a prototype

For an incremental sync, compare changed prototype paths, watched product paths and the target OS version against the committed baseline. Preserve intentional app-only changes in `divergences` and suggest corresponding improvements to the prototype.

Resolve conflicting evidence in this order. Start with observed prototype behavior, then the user's exact instructions, then observed environment controls and data flow. Use stories or documentation only as supplementary context.

Build or update the app using the brief, recorded expectations, data artifacts, versioned platform guidelines, named visual references and preserved divergences. Follow repository conventions when starting from scratch. Check for launch arguments, seed scripts, debug menus or preview stores before adding debug-only hooks. Verify launch with the relevant datasets and environments before comparing the two interfaces.

### When refining an existing app

Use the brief, design intent, platform guidelines and product code to identify expected visual states and motion for blind review. The initial recording shows current behavior and may contain defects. Check it against those expectations in Step 3, then fix confirmed defects and replay the affected paths.
