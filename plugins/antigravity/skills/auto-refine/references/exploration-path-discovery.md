# Autonomous Exploration State Graph & Interactive Discovery (`autorefine.py exploration-map`)

## 1. Core Principle: Zero-Confirmation Autonomous Discovery

- **Never block the user to confirm exploration paths.** Seed initial launch states and high-priority edges autonomously, begin refining right away, and expand `exploration_map.json` as new screens, states, sheets, menus, or environment combinations are discovered.

## 2. Identifying Interactive Opportunities (`exploration_map.json` + `ui-capture`)

- At each state, discover controls from four surfaces:
  1. **Accessibility Tree and menu bar:** macOS `cua-driver` (`AXButton`, `AXPopUpButton`, `AXTextField`, `AXTabGroup`, `AXScrollArea`, `AXOutline`, `AXTable`, `AXList`, `AXSheet`, `AXMenuBar`/`AXMenuItem` shortcuts, and focus attributes `AXMain`/`AXFocused`/`AXFocusedUIElement`); iOS/iPadOS `XCUIApplication().debugDescription`; Web Playwright accessibility snapshots.
  2. **Responder chain and event handlers:** inspect `NSResponder` / `UIResponder`, `nextResponder`, target-action selectors, SwiftUI gestures/commands, or DOM event listeners to find interactive controls on custom views that lack accessibility labels.
  3. **Keyboard shortcuts, focus loops, and arrow-key navigation:** exercise `Cmd+,`, `Cmd+W`, `Esc`, `Return`, `Space`, `Tab`/`Shift+Tab` key-view loops, and arrow keys (`Up`/`Down`/`Left`/`Right`) inside outline/table/list/tab containers.
  4. **Runtime environment or dataset triggers:** exercise window resize handles, appearance toggles (`light`/`dark`), Reduce Motion, Simulator orientation/Dynamic Type controls, network toggles, and workspace or dataset switchers.
- Use any surface to locate a target, but **always execute through real user input via `ui-capture`**—never `AXPress` or direct state injection.
- Record every explored state and transition in `exploration_map.json` from the permanent virtual `entry` node using `launch`, `ui_action`, `environment_change`, and `dataset_change` edges.

## 3. Managing `<session_dir>/exploration_map.json` (v2 Single-Root State Graph)

Initialize the map once per session (automatically seeded with the permanent virtual `{"id": "entry", "kind": "entry"}` node, which has no screen, no environment, and no dataset):

```bash
python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map init --map "$session_dir/exploration_map.json"
```

### Graph Ontology (`nodes[]` + `edges[]`)

- **Virtual entry node (`entry`):** Permanent root for every launch configuration (`launch` edges always start at `entry` and target a state node). Never attach `screen`, `environment`, or `dataset_id` to `entry`.
- **State nodes (`kind: "state"`):** Self-contained `(screen, environment, dataset_id)` tuples. `screen` must be a canonical lowercase slug (`^[a-z][a-z0-9_-]*$`) naming one logical UI screen or modal (`devices_canvas`, `detail_panel`, `comment_sheet`).
- **Typed edges (`edges[]`):**
  - `launch`: `entry -> state` (initial launch under a chosen environment and dataset).
  - `ui_action`: `state -> state` (click, tap, drag, keyboard shortcut, or responder-chain action; record `action` and `surface: {"kind": "...", "target": "..."}`).
  - `environment_change`: `state -> state` (mid-flow appearance switch, window resize, rotation, or network change; record `delta: {...}`).
  - `dataset_change`: `state -> state` (mid-flow dataset swap or child scenario dataset; record `dataset_id`).
- **Captures & linkage:** Attach `source_capture`, `initial_capture`, and `final_capture` directly on each edge (`record-capture`), link `behavior_ids[]` to `behaviors.json`, and store defects separately in `<session_dir>/defects.json` referencing `node_ids[]`, `edge_ids[]`, and `behavior_ids[]`.

```bash
python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map upsert-node \
  --map "$session_dir/exploration_map.json" \
  --node-id "s0" --screen "devices_canvas" --title "Devices" \
  --environment-json '{"appearance":"light","window_size":"1280x800","network":"online"}' \
  --dataset-id "standard_devices"

python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map upsert-node \
  --map "$session_dir/exploration_map.json" \
  --node-id "s1" --screen "detail_panel" --title "Device Detail" \
  --environment-json '{"appearance":"light","window_size":"1280x800","network":"online"}' \
  --dataset-id "standard_devices"

python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map upsert-node \
  --map "$session_dir/exploration_map.json" \
  --node-id "s2" --screen "detail_panel" --title "Device Detail (Dark Compact)" \
  --environment-json '{"appearance":"dark","window_size":"760x800","network":"online"}' \
  --dataset-id "standard_devices"

python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map upsert-edge \
  --map "$session_dir/exploration_map.json" \
  --edge-id "e0" --kind launch --from-node "entry" --to-node "s0" \
  --behavior-ids "devices_list_loads" --status pending

python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map upsert-edge \
  --map "$session_dir/exploration_map.json" \
  --edge-id "e1" --kind ui_action --from-node "s0" --to-node "s1" \
  --action "Select MacBook-Air" \
  --surface-json '{"kind":"responder_chain","target":"selectDevice:"}' \
  --behavior-ids "device_panel_open" --status pending

python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map upsert-edge \
  --map "$session_dir/exploration_map.json" \
  --edge-id "e2" --kind environment_change --from-node "s1" --to-node "s2" \
  --delta-json '{"appearance":"dark","window_size":"760x800"}' \
  --behavior-ids "detail_adapts_dark_compact" --status pending
```

Validate single-root reachability from `entry` and inspect summary coverage at any time:

```bash
python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map validate --map "$session_dir/exploration_map.json"
python3 "$SKILL_SCRIPTS/autorefine.py" exploration-map summary --map "$session_dir/exploration_map.json"
```
