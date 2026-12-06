# UX-8: Per-Round Isolated Focus and Keyboard Arrow Navigation

## Sidebar Navigation Modes and Round Focus Filter (`RG-1`)

```text
+-----------------------------------+
| <- All Sessions                   |
| IOS                               |
| Reader          [Cal] [i] [Theme] |
| 6 rounds · 4/4 paths · 5/5 fixed  |
| ================================= |
| [ Exploration Map      6 screens ]|
| [ By Round | By Path | All Issues]|
| (Refined (4)) (All (6))      ↑/↓  |
+-----------------------------------+
| | Round 1                2 fixed  |
| | Open Article & Comment Sheet    |
| | Wave 1 · 1m 35s                 |
|   Round 3                1 fixed  |
|   Reader Typography Popover       |
|   Wave 1 · 2m 10s                 |
+-----------------------------------+
```

- When served over HTTP under `/runs/<session_id>/` or `/sessions/<session_id>/`, the top back link in `Left Navigation Sidebar` (`RG-1`) reads `← All Sessions` (and mobile `#mobile-topbar` renders the back button with `aria-label="All sessions"`), returning directly to `Session Catalog List` (`RG-6`) at `/`.
- `.sidebar-controls .segmented` in `RG-1` provides three tabs:
  - `By Round` (`#mode-round-btn`, `state.mode === 'round'`)
  - `By Path` (`#mode-path-btn`, `state.mode === 'exploration_path'`)
  - `All Issues` (`#mode-issues-btn`, `state.mode === 'all_issues'`)
- When `MODEL.rounds` is non-empty, `state.mode` defaults to `'round'` on initial load (honoring optional `?mode=round|path|issues` and `?round=<round_id>` query parameters when present).
- Inside `#nav-round-section`, `Round Focus Filter` renders two pill buttons:
  - `Refined (<rounds_refined>)` (`#round-filter-refined`)
  - `All (<rounds_total>)` (`#round-filter-all`)
  - `state.roundFilter` defaults to `'refined'` whenever `rounds_refined > 0`, falling back automatically to `'all'` when `rounds_refined === 0` so the list is never blank on a zero-defect campaign.
- In `All Issues` mode (`#nav-issues-section`), `.filters-bar` adds `#filter-round` (`All Rounds` plus each round in `MODEL.rounds`), and defect cards in `By Path` and `All Issues` render a `[data-jump-round="<round_id>"]` chip that switches directly to that round in `By Round` mode.

## Isolated Round Stage (`RG-2`), Shared Exploration Map, and Steps Sync (`RG-4`)

- Selecting a round in `By Round` mode updates all three workbench columns together while keeping the Session-wide `Exploration Map` shared across all rounds:
  - **`Center Review Stage` (`RG-2`)**:
    - Renders the round header (`Round <index>: <primary_path_title>` or `Round <index>`) alongside wave badge (`Wave <wave>`), commit SHA when banked, formatted round duration when recorded, path summary (`Entry: <entry_screen>`, `Scene: <focus_screen>` when distinct, and `Direct Entry` when applicable), and `Entrance Overview` (`RG-3`) for the round's primary path.
    - Renders `Fixed Issues (<N>)` containing **only** the Before/After defect comparison cards attributed to the selected round (`renderDefectCardHtml`).
    - When the selected round has zero attributed defects (a clean audit pass inspected under the `All` filter), renders a `.round-clean-pass` card stating that the round exercised its exploration path and passed audit checks without requiring code changes.
  - **`Exploration Steps Panel` (`RG-4`)**:
    - Displays the ordered steps of the selected round's primary path and marks every step matching any `defect.step_index` resolved in that round as `.active` (`Issue Step`).
  - **Shared `Exploration Map` (`#map-view`)**:
    - Synchronizes `state.selectedPathId` to the selected round's `primary_path_id` so the shared Exploration Map highlights the route exercised by that round. Clicking a screen node directly on the Exploration Map switches to `By Path` (`exploration_path`) and cycles ranked paths for that screen as specified in `UX-5`.

## Keyboard Up and Down Arrow Navigation

- Pressing `ArrowDown` advances to the next item (`stepNavigation(1)`) and pressing `ArrowUp` moves to the previous item (`stepNavigation(-1)`) in the active mode:
  - In `By Round` mode: steps through the currently visible rounds (`Refined` or `All`), updating `RG-1` (scrolling the active `.path-item.active` button into view via `scrollIntoView({ block: 'nearest' })`), `RG-2`, `RG-4`, and `#map-view`, and resetting `.stage-pane` scroll to the top.
  - In `By Path` mode: steps through `MODEL.paths`.
  - In `All Issues` mode: steps through `filteredDefects()`.
- Safety guards ignore `ArrowUp` and `ArrowDown` whenever:
  - Any modifier key (`e.metaKey`, `e.ctrlKey`, `e.altKey`, or `e.shiftKey`) is pressed;
  - `e.target` is inside `input`, `textarea`, `select`, `video`, or `[contenteditable="true"]`;
  - Any modal overlay (`#lightbox`, `#calibration-modal`, `#info-modal`) is open, or `#map-view` is in mobile fullscreen mode (`!isDesktop() && state.mapMode === 'fullscreen'`).
