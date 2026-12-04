# UX-1: Workbench Shell and Exploration Steps Panel

## Desktop Three-Column Layout (Wide Viewport)

```text
+------------------+----------------------------------+--------------------+
| RG-1             | RG-2                             | RG-4               |
| Left Nav Rail    | Stage Topbar (Prev/Next/Steps)   | Exploration Steps  |
| - Session Header | Path Header                      | - Step 1 ...       |
| - Display Calib  | - Entrance Overview (RG-3)       | - Step 2 ...       |
| - Map Trigger    | - Fixed Issues (Defects List)    | - Step 3 ...       |
| - Path / Issues  |                  [PiP Map Float] | [Collapse Button]  |
+------------------+----------------------------------+--------------------+
```

- When viewport width is at least `1280px` and the remaining center column satisfies width headroom checks (`>= 520px`, and `>= 1440px` viewport when reviewing wide `tablet` or `desktop` captures unless manually expanded), `.app-shell` renders three docked columns (`var(--sidebar-w) minmax(0, 1fr) var(--steps-w)`).
- When the viewport is narrower than `1280px`, crowded by wide captures, or manually collapsed by the user, `.app-shell` applies `.steps-overlay-mode`, collapsing `RG-4` out of flow while keeping `#top-steps-btn` in `#stage-topbar` to toggle `#steps-drawer.open`.

## Exploration Steps Content Rules

- Inline `.steps-trail` inside `#stage-review-content` is removed in all desktop and mobile views so `Entrance Overview` and `Fixed Issues` appear immediately beneath the path header.
- Path headers in `RG-2` display `Entry: <entry_screen>`, append `Scene: <focus_screen>` whenever `focus_screen` differs from `entry_screen`, and surface a `Direct Entry` badge when `direct_entry` is `true`.
- In `By Path` mode, `#steps-drawer` renders all ordered steps of the selected exploration path, prefixing `#steps-panel-subtitle` with `Direct Entry ·` when `direct_entry` is `true` even when the graph bridge is omitted by solid-reachability suppression.
- In `All Issues` mode, `#steps-drawer` renders the selected defect's parent exploration path steps and highlights the active step matching `defect.step_index`.

## Mobile Header and Drawer (`<= 700px`)

```text
+-------------------------------------------------------+
| AppName  10/10 fixed     [ i ]  [ Theme ]  [ Steps ]  |  <- RG-5
+-------------------------------------------------------+
| Path Title / Meta                                     |
| Entrance Overview (RG-3)                              |
| Fixed Issues ...                                      |
+-------------------------------------------------------+
```

- Within `#mobile-topbar .mobile-topbar-actions`, `#mobile-steps-btn` is placed immediately to the right of `#mobile-info-btn` and `#mobile-theme-toggle`.
- Tapping `#mobile-steps-btn` opens `#steps-drawer` as a right-aligned slide-over panel above `.drawer-backdrop`, closing any open navigation sheet cleanly.
- Opening `#steps-drawer` or `#nav-drawer` on mobile (`<= 700px`) applies `body.drawer-scroll-lock` (`position: fixed` preserving exact `window.scrollY`), and non-passive `touchmove`/`wheel` guards on `#drawer-backdrop`, `#steps-drawer`, and `#nav-drawer` block background scroll chaining whenever the drawer does not overflow or hits scroll boundaries, restoring exact `window.scrollY` when closed.
