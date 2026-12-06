# Report Reviewer User Stories

## US-30: Entrance Overview Context Without Unscientific Comparisons

- **Story**: As a report reviewer, I want each exploration path to open with an `Entrance Overview` showing the path's entry screen so I immediately understand what the scene looks like without scrolling past a misleading static cross-frame comparison.
- **Rules**:
  - When baseline and final entrance snapshots exist and differ visually beyond minor status-bar clock/battery changes, render an interactive Before/After comparison (`Wipe Slider` and `Side-by-Side`).
  - When the entrance screen did not visually change or only one entrance snapshot exists, render a single clean preview image with no comparison toggle controls.

## US-31: Desktop Rightmost Exploration Steps Panel

- **Story**: As a desktop report reviewer, I want `Exploration Steps` placed in a dedicated panel on the far right of the workbench so `Fixed Issues` sit near the top of the center review stage while navigation steps stay visible alongside them.
- **Rules**:
  - On wide desktop viewports (`>= 1280px` with sufficient center stage room), dock the left navigation rail (`RG-1`), center review stage (`RG-2`), and rightmost `Exploration Steps` panel (`RG-4`) in a three-column layout.
  - On narrower desktop viewports (`< 1280px`, such as a 13-inch MacBook with docked sidebars, or when viewing wide tablet/desktop captures that crowd the center stage), automatically collapse the right panel into a topbar-triggered slide-over drawer while keeping manual toggle controls available at all desktop widths.
  - When browsing in `All Issues` mode, display the active defect's parent path steps in the `Exploration Steps` panel and highlight the step matching `defect.step_index`.

## US-32: Mobile Topbar Exploration Steps Drawer

- **Story**: As a mobile report reviewer, I want an `Exploration Steps` menu button placed immediately to the right of the Session Overview and theme toggle buttons in the top bar so I can open steps on demand while keeping the vertical feed focused on the scene and fixed issues.
- **Rules**:
  - Render the mobile topbar action buttons in order: Session Overview (`#mobile-info-btn`), theme toggle (`#mobile-theme-toggle`), and Exploration Steps menu (`#mobile-steps-btn`).
  - Tapping `#mobile-steps-btn` opens a slide-over drawer displaying `Exploration Steps`, dismissible via close button, backdrop tap, Escape, or browser back navigation.

## US-33: Dual-Bound Physical and Available-Space Media Sizing

- **Story**: As a desktop report reviewer across both external 27-inch monitors and 13-inch laptops, I want captured phone, tablet, and desktop screenshots and clips sized to match their physical dimensions on large monitors while automatically scaling down when remaining center stage space is tighter.
- **Rules**:
  - Compute the scale factor as `s = min(1.0, W_avail / W_phys, H_avail / H_phys)` for single frames, wipe comparisons, side-by-side pairs, and stitched videos.
  - Preserve click-to-zoom lightbox inspection at full resolution whenever media is scaled down by physical or viewport bounds.

## US-34: One-Time Per-Display Physical Size Calibration

- **Story**: As a reviewer who wants exact millimeter-for-millimeter device size matching on screen, I want a lightweight display calibration control saved locally per monitor so I only calibrate a monitor once across reports.
- **Rules**:
  - Default uncalibrated desktop CSS pixel density to `110.0 CSS px/in` so phone screenshots render near natural handheld proportions without requiring user action.
  - Provide monitor diagonal presets and an ISO ID-1 card (`85.60 mm`) ruler slider stored in `localStorage` keyed by screen width, height, and `devicePixelRatio`.

## US-35: Single-Rooted Exploration Map and Multi-Path Node Navigation

- **Story**: As a report reviewer, I want the Exploration Map to be anchored at the application's single launch screen (`root_screen`) with canonical screen nodes reused across test variants, dashed `direct_entry` bridges for non-root launches when no solid path exists yet, and click cycling across paths sharing a screen node.
- **Rules**:
  - Every `exploration_map.json` session declares a single `root_screen` rendered at Layer 0 with a non-overlapping `ROOT` indicator.
  - Non-root test launches marked `direct_entry=true` connect via a dashed forward edge from `root_screen` to `entry_screen` only when `entry_screen` is not already reachable via solid `transition` steps from `root_screen` (minimized across non-solid source strongly connected components).
  - Clicking a screen node prioritizes defect-bearing and `focus_screen`-matching paths for that screen and cycles through all matching paths on repeated clicks.
  - Fullscreen mode renders a compact edge legend distinguishing solid transitions, dashed `direct_entry` bridges, and dotted top-arch return/self-loop edges; Picture-in-Picture mode hides the legend to keep the viewport unobstructed.

## US-36: Decoupled Path Entry and Focus Scene Overview

- **Story**: As a report reviewer, I want `Entrance Overview` (`RG-3`) to display the path's `focus_screen` while `entry_screen` strictly tracks where the path's recorded steps start so multi-step paths from `feed_inbox` still show their target scene context.
- **Rules**:
  - When `steps` is non-empty, `entry_screen` matches `steps[0].from_screen` for topological integrity while `focus_screen` identifies the primary scene represented in `Entrance Overview`.
  - When `focus_screen` differs from `entry_screen`, the path header displays both `Entry: <entry_screen>` and `Scene: <focus_screen>`.

## US-37: Review Cohesive Change-First Defect Modification Bullets Without Log or Code Clutter

- **Story**: As a report reviewer inspecting Before/After screenshots and clips, I want a concise bullet-point `What Changed` summary that states what visually changed before any triggering condition, with source-level implementation details tucked into a collapsible disclosure and unlabelled pixel-diff chips kept out of the bottom caption area.
- **Rules**:
  - Each `What Changed` bullet is a concise, grammatically complete, plain-language sentence using standard UI terminology that opens with the UI element and concrete visual change before stating any triggering condition.
  - Code-level fix notes (`fix_summary`) and modified file paths (`changed_files`) sit inside a single collapsed-by-default `Implementation Details` disclosure panel rather than cluttering the primary visual review area.
  - Unlabelled auto-generated pixel-diff chips (`Pixel diff #1`, `Pixel diff #2`) are omitted beneath the media stage while the toolbar `Pixel Diff` overlay toggle remains available, leaving the bottom chip row exclusively for semantic `AI Audit` callouts.

## US-38: Navigate Mobile Exploration Map with Native Map Gestures and Report-Aligned Screen Inspector

- **Story**: As a mobile report reviewer exploring a multi-screen graph on a phone or tablet, I want the Exploration Map to support native map and photo gestures (single-tap in-map selection card, double-tap node focus/reset, double-tap canvas zoom/reset, one-thumb double-tap-drag zoom, pinch-to-zoom, and interruptible inertial panning) styled seamlessly in the report page's quiet stone/zinc design language.
- **Rules**:
  - Single-tapping a screen node on mobile selects and highlights the node in-place and opens a docked bottom inspector sheet without closing the map; navigating to the Review stage happens explicitly when tapping `Open Path`.
  - Double-tapping a screen node focuses and centers it at readable detail scale (or resets to Fit when already focused) without leaving the map or double-advancing ranked path cycling.
  - Double-tapping empty map space zooms in around the tap coordinate (or resets to Fit when already zoomed in), holding and dragging vertically on the second tap performs continuous one-thumb zoom, and flick panning coasts smoothly with immediately interruptible inertia.

## US-40: Browse Historical AutoRefine Sessions on the Report DevServer Homepage

- **Story**: As a report reviewer returning to the Report DevServer homepage (`/`), I want to see a clear list of all historical AutoRefine Sessions (`RG-6`) with their round counts and fix metrics so I can open any Session's Comparison Report page by clicking or using `Up` / `Down` + `Enter` keys and return via `← All Sessions`.
- **Rules**:
  - The Report DevServer homepage (`/`) labels each AutoRefine skill invocation as a `Session` (`<AppName> Sessions`, `Auto Refine · Sessions`, `Latest Session →`, and `← All Sessions` inside HTTP-served Comparison Reports) rather than conflating an outer skill invocation with an inner refinement round.
  - Each row in `Session Catalog List` (`RG-6`) displays its timestamp, session identifier, platform, round count badge (`<rounds_total> rounds · <rounds_refined> refined` when round data is present), path pass ratio, and fixed defect ratio, and opens that Session's Comparison Report page when clicked.
  - Pressing `ArrowDown` and `ArrowUp` on the homepage highlights visible session rows sequentially and pressing `Enter` navigates into the highlighted Session's Comparison Report page.

## US-41: Focus on Per-Round Isolated Refinements with Shared Map and Arrow-Key Navigation

- **Story**: As a report reviewer inspecting a multi-round or 24-hour AutoRefine Session, I want to select an individual `Round` in `Left Navigation Sidebar` (`RG-1`) and step between rounds with `Up` and `Down` arrow keys so `Center Review Stage` (`RG-2`) isolates what each Round refined while keeping one shared `Exploration Map` across the Session.
- **Rules**:
  - All rounds within one Session share a single `exploration_map.json` and visual `Exploration Map` because application features remain stable across the rounds of one AutoRefine invocation.
  - `Left Navigation Sidebar` (`RG-1`) provides three primary navigation tabs (`By Round`, `By Path`, and `All Issues`), defaulting to `By Round` whenever round entries exist.
  - `By Round` filters to rounds with refinements (`Refined`) by default when at least one round resolved a defect, and provides a one-click `All` toggle to inspect zero-defect clean audit rounds.
  - Selecting a round updates `Center Review Stage` (`RG-2`) to show that round's metadata (wave, commit when banked, duration, and target path), scene context via `Entrance Overview` (`RG-3`), and only the defects refined in that round (or a clean-pass summary card when zero defects occurred), while synchronizing `Exploration Steps Panel` (`RG-4`) and the highlighted path on the shared `Exploration Map`.
  - Pressing `ArrowUp` and `ArrowDown` steps cleanly to the previous or next item in the active navigation mode (`By Round`, `By Path`, or `All Issues`) without hijacking keystrokes inside form inputs, select menus, video elements, or open modal overlays.
