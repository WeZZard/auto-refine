# Studying and synchronizing a prototype

## Decide what to preserve

- Work from the locked snapshot and its local assets throughout the session. If the source selection changes, lock it again before studying it. Use named visual references as supporting material.
- Resolve conflicting evidence in this order. Start with observed prototype behavior, then the user's exact instructions, then observed environment controls and data flow. Use stories or documentation only as supplementary context.
- For an incremental sync, compare changed prototype paths, watched product paths and the target OS version against the committed baseline. Include carried `pending_items`. Preserve intentional product-only changes in `divergences` and suggest corresponding prototype improvements.
- Keep the exploration map and raw evidence local to this session. The committed per-target baseline carries the source and destination revisions, recorded differences and unfinished work between sessions.

## Observe the running prototype

Operate the locked source with real input. Write the following artifacts under the session's `source/` directory. Omit the schema, datasets and flow only when there is no domain mock data.

1. **Environment controls.** In `environment.json`, record each control's ID, kind (switch, slider, option or parameter), allowed values or range, and default. Include applicable platform controls such as appearance, window size, orientation, Dynamic Type, Reduce Motion, locale and connectivity. Test defaults, then boundaries, then pairs of controls that interact.
2. **Data schema.** Inspect fixtures, store defaults, preview data and mock handlers. Describe domain entities and persistent workspace state in `data_schema.json` using JSON Schema Draft 2020-12. Cover required and nullable fields, enums, bounds and reusable `$defs`. Exclude transient hover, popover and animation state.
3. **Datasets.** Save one compact `datasets/<id>.json` per distinct layout or behavior. Cover empty, standard, dense, long or right-to-left copy, missing optional fields, errors and pending loads. Validate each dataset against the schema. Use a seed preset for large stores.
4. **Data flow.** In `data_flow.json`, describe each `trigger`, `reads`, `writes` and visible effect (`drives_ui`). Use `dataset_load`, `user:<action>`, `env.<control>` or `async:<event>` for the trigger and JSON Pointers for the data involved. Verify loading, editing, environment changes and recovery by operating the prototype. Pure styling changes belong with screen behaviors.
5. **Screen behaviors.** For each in-scope transition, record one observable expectation per Given / When / Then statement. Cover presence, placement, motion, copy and state. Use the language of the interface and attach ordered source images. Keep implementation details and selectors out of the observation.
6. **Interactive opportunities.** Apply the discovery checklist in the main skill to the prototype too. Include controls hidden behind focus, keyboard shortcuts, changes of environment and dataset switches. Record each mid-flow change on its own edge.

## Build or update the product

Use the brief, observed behaviors, data artifacts, versioned guidelines, named references and preserved divergences together. Check for existing launch arguments, seed scripts, debug menus, preview stores or mock loaders before adding debug-only hooks. When starting from scratch, follow the repository conventions and the user's instructions. Verify launch with the relevant datasets and environments before comparing the two products.
