# Behavior discovery

Explore the source to discover behaviors. Inspect the current state, exercise a path, observe the response and record the transition. Expand to newly reachable actions, environments and datasets as you go.

## 1. Determine the discovery scope

Identify the source and destination in `brief.json`. For a distinct source, explore its locked snapshot and local assets. If the source selection changes, lock it again before continuing. When `self_reference == true`, explore the destination in place.

Prioritize changed paths and carried `pending_items` in `incremental_scope`. Keep the exploration map and raw evidence local to the session. The committed per-target baseline carries revisions, intentional differences and unfinished work between sessions.

Save the source's environment and data under the session's `source/` directory. When exploring additional paths in the destination, record their conditions on the map and leave the source's recorded conditions intact.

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

Use `html_capture.mjs` with the session lock when the source is an HTML prototype. Use `ui-capture` for other sources and for destination runs. Drive each path with real input. Capture the starting state, the full transition and the settled result, including delayed responses.

Watch what appears, moves or disappears. Check placement, copy, focus and state. For example, clicking **Close** is the action. The inspector sliding right and fading is the behavior. An instant dismissal can produce the same final frame.

## 6. Build the exploration map

Keep a separate state for each screen, environment and dataset combination. Create nodes before their edges. Connect the permanent virtual `entry` node to the initial state with a `launch` edge. Give each subsequent transition its own edge, including mid-flow changes.

- For `ui_action`, record the action and interaction surface (kind and target).
- For `environment_change`, record the settings that changed and their new values.
- For `dataset_change`, record the new dataset ID.

## 7. Record observations and expectations

Describe what happened in the language of the interface. Keep selectors and implementation details out of observations.

- **Source expectations.** When the source is a prototype, use `exploration-map upsert-behavior` to attach one Given / When / Then statement to the edge for each in-scope behavior. Describe a single observable outcome and supply ordered source frames.
- **Destination observations.** Keep the first verified destination recording as `initial_capture`. Never use destination frames as prototype evidence. When the destination is its own source, its observed behavior may contain defects. Derive expectations from the design intent as described in section 8.

## 8. Apply findings to the destination

### When the source is a prototype

For an incremental sync, compare changed source paths, watched destination paths and the destination OS version against the committed baseline. Preserve intentional changes unique to the destination in `divergences` and suggest corresponding improvements to the source.

Resolve conflicting evidence in this order. Start with observed source behavior, then the user's exact instructions, then observed environment controls and data flow. Use stories or documentation only as supplementary context.

Build or update the destination using the brief, recorded expectations, data artifacts, versioned platform guidelines, named visual references and preserved divergences. Follow repository conventions when starting from scratch. Check for launch arguments, seed scripts, debug menus or preview stores before adding debug-only hooks. Verify launch with the relevant datasets and environments before comparing the destination with the source.

### When the destination is its own source

Use the brief, design intent, platform guidelines and the destination's code to identify expected visual states and motion for blind review. Check the initial recording against those expectations in Step 3, then fix confirmed defects and replay the affected paths.
