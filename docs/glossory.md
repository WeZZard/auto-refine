# Glossary

## Terms

- **Entrance Overview**: The per-path visual context section showing what the entry screen of an exploration path looks like, displaying a single frame when visually unchanged or a Before/After comparison when the entrance screen changed.
- **Exploration Steps Panel**: The dedicated rightmost desktop workbench column (and slide-over drawer on narrow desktop or mobile viewports) that lists the ordered navigation steps of the active path or active defect.
- **Physical Size Bound**: The natural CSS pixel width and height corresponding to a captured device's real millimeter screen dimensions under the viewer display's CSS pixel density.
- **Dual-Bound Media Scaling**: The sizing rule that scales screenshots and comparison videos by `min(1.0, W_avail / W_phys, H_avail / H_phys)` so media never exceeds its physical size or the remaining available stage dimensions.
- **Display Calibration**: A one-time per-display browser setting stored in `localStorage` under screen geometry keys to map CSS pixels to real millimeters on the reviewer's monitor.
- **Root Screen**: The single canonical launch screen (`root_screen`) declared for an `exploration_map.json` session, pinned to Layer 0 of the Exploration Map graph.
- **Canonical Screen Slug**: A normalized ASCII identifier (`^[a-z][a-z0-9_-]*$`) representing one logical UI destination or modal surface rather than a device, orientation, appearance, or prose defect description.
- **Direct-Entry Edge**: A dashed forward graph edge from `root_screen` to a path's `entry_screen` representing a test that launched directly into a non-root screen, automatically omitted in the graph once a solid step path from `root_screen` reaches `entry_screen`.
- **Focus Screen**: The primary target screen (`focus_screen`) showcased in a path's `Entrance Overview`, decoupled from the path's topological starting screen (`entry_screen`).
- **What Changed Bullets**: A structured list (`what_changed`) of concise, grammatically complete, plain-language sentences using standard UI terminology in Change-First, Condition-After order to explain what visually improved on a defect card.
- **Implementation Details Disclosure**: A collapsed-by-default disclosure panel (`<details class="impl-details">`) on a defect card that groups source-level technical change notes (`fix_summary`) and modified source file paths (`changed_files`).
- **Mobile Map Inspector Sheet**: A compact docked inspector surface (`#map-node-sheet`) resting above `.mobile-dock` inside the mobile Exploration Map that displays the selected screen's metadata, active path strip, `Focus`, `Next Path`, and `Open Path` actions without closing the map on tap.
- **One-Thumb Drag Zoom**: A single-handed mobile map gesture where holding and dragging vertically on the second tap of a double-tap smoothly zooms in (downward) or out (upward) around the tap anchor.
- **Work Item**: One command with its working directory, environment, label and time limit, submitted to a queue and run by its own detached runner.
- **Test-Time Queue**: The machine-global, one-slot, first-in-first-out `test` queue shared by every `auto-refine` session in every agent runtime on one machine.
- **Merge Queue**: A one-slot, first-in-first-out queue for landing work on one target repository and branch; each merge target has its own.

## Identifier Prefixes

- `DC`: Project design and workflow decision entries logged in `docs/decisions.md`.
- `RO`: Re-prompt avoidance option identifiers for macOS screen recording permissions.
- `CK`: Setup and preflight check stages in `auto-refine` target configuration.
- `RL`: Release milestone scopes tracked in `docs/engineering-backlog.md`.
- `US`: User stories under `docs/user-stories/`.
- `RG`: Named comparison report layout regions (`RG-1` through `RG-5`) under `docs/ux/`.
- `UX`: User experience specifications under `docs/ux/`.
- `AR`: Architecture components and contracts under `docs/arch/`.
- `AC`: Acceptance criteria under `docs/acceptance/`.
