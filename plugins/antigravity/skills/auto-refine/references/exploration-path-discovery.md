# Autonomous Exploration Path Discovery (`exploration_map.py`)

Use this reference to discover and track **exploration paths** autonomously—without asking the user to review or confirm application flows beforehand.

## 1. Core Principle: Zero-Confirmation Autonomous Discovery

- **Never block the user to confirm exploration paths.** Users launch `auto-refine` expecting immediate progress, not hours of upfront manual path review.
- Rely on live application inspection, available design specifications, navigation source code, existing tests, and general domain knowledge to map the app autonomously.
- **Interleaved exploration and refinement:** Seed initial core paths right after launch, start optimizing the highest-priority path immediately, and expand `exploration_map.json` incrementally as new screens, sheets, menus, or controls are revealed.

## 2. Discovering Actions from the Accessibility Tree

Launch or inspect the running application and read its Accessibility Tree to understand both reachable screens and what actions each control supports:

- **macOS (`cua-driver`)**: Snapshot the Accessibility Tree via `cua-driver` (`get_accessibility_tree` / `snapshot`) to inspect visible control roles (`AXButton`, `AXPopUpButton`, `AXTextField`, `AXTabGroup`, `AXScrollArea`, `AXOutline`, `AXTable`, `AXList`, `AXSheet`), titles, enabled states, and value attributes. Also inspect `AXMenuBar` / `AXMenuItem` (`AXMenuItemCmdChar`, `AXMenuItemCmdModifiers`) to discover menu-driven keyboard shortcuts alongside visible buttons, and read window/control focus attributes (`AXMain`, `AXFocused`, `AXFocusedUIElement`) to trace active window state and key-view focus order.
- **iOS / iPadOS (`XCTest` / Simulator)**: Inspect `XCUIApplication().debugDescription` or accessibility identifiers/labels/traits (`button`, `tab`, `searchField`, `adjustable`, `sheet`) to enumerate interactive controls and navigation destinations.
- **Web (Playwright / Chrome DevTools)**: Capture the accessibility snapshot (`role`, `name`, `expanded`, `selected`, `checked`, `disabled`, `href`) to trace routes, dialogs, forms, and interactive states.

Supplement the live Accessibility Tree with:
1. Design specs or UI mockups (if present in the workspace).
2. Navigation routers, view controllers, and window/sheet entry points in source code.
3. Existing UI test scenarios.

## 3. Managing `<session_dir>/exploration_map.json`

Initialize the map once per session:

```bash
python3 "$SKILL_SCRIPTS/exploration_map.py" init \
  --map "$session_dir/exploration_map.json" \
  --session-id "$session_id" \
  --app-name "<AppName>" \
  --platform "<Platform>" \
  --discovery-source accessibility_tree \
  --discovery-source source_code
```

Register screens and exploration paths (any screen referenced in `entry_screen` or `steps` is auto-registered if not yet present):

```bash
python3 "$SKILL_SCRIPTS/exploration_map.py" upsert-screen \
  --map "$session_dir/exploration_map.json" \
  --screen-id "inbox_feed" \
  --title "Inbox Feed" \
  --accessibility-summary "Split-view sidebar + artifact feed list + compose toolbar button"

python3 "$SKILL_SCRIPTS/exploration_map.py" upsert-path \
  --map "$session_dir/exploration_map.json" \
  --path-id "open_detail_and_comment" \
  --title "Open Artifact Detail & Add Comment" \
  --priority P0 \
  --entry-screen "inbox_feed" \
  --discovery-source accessibility_tree \
  --steps-json '[
    {"from_screen":"inbox_feed","to_screen":"artifact_detail","action":"Select artifact row","accessibility_target":"button: Artifact Row","expected_outcome":"Detail canvas opens"},
    {"from_screen":"artifact_detail","to_screen":"comment_sheet","action":"Tap Comment button","accessibility_target":"button: Add Comment","expected_outcome":"Comment sheet rises cleanly"}
  ]'
```

Check remaining work at any time (especially after context compaction):

```bash
python3 "$SKILL_SCRIPTS/exploration_map.py" summary --map "$session_dir/exploration_map.json"
```

## 4. Desktop Keyboard Ergonomics & Focus Traversal Paths (`macos` / `web`)

When targeting desktop applications (`macos` or desktop `web`), do not limit exploration paths to pointer clicks. Seed explicit keyboard-driven exploration paths and steps that exercise:

- **Standard macOS Window & App Shortcuts:**
  - `Cmd+,`: Open Settings/Preferences (when a Settings menu item or window exists) and verify window presentation and dismissal.
  - `Cmd+W`: Close the active window or modal sheet and verify clean reopen or state retention afterward.
  - `Esc`: Dismiss a modal sheet, popover, or menu, or cancel inline editing cleanly without leaving stranded focus rings or half-dismissed chrome.
  - `Return` / `Enter`: Activate the default button or confirm focused submission/navigation.
  - `Space`: Toggle focused buttons, checkboxes, disclosures, or segmented controls.
- **Full Keyboard Focus Loop & Container Navigation:**
  - `Tab` and `Shift+Tab` key-view traversal across toolbar, sidebar, and main content controls, verifying a predictable loop with zero focus traps and crisp unclipped focus rings.
  - Arrow keys (`Up` / `Down` / `Left` / `Right`) inside `AXOutline`, `AXTable`, `AXList`, and `AXTabGroup` containers to validate selection tracking, scroll-into-view, and focus continuity.
