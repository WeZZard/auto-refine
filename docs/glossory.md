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
- **Session**: One complete execution of the `auto-refine` skill (`<session_id>` under `.auto-refine/runs/<session_id>/`), owning a single shared `exploration_map.json`, controller `state.json`, and self-contained comparison report (`report/index.html`).
- **Refinement Round**: A single iterative audit-and-fix pass (`round_id`, such as `round_01`) inside a Session that explores a path on the Session's shared Exploration Map and records zero or more resolved defects.
- **Session Catalog List**: The historical list of AutoRefine Sessions (`RG-6`) rendered at `GET /` on the Report DevServer (`serve_reports.py`).
- **Round Focus Filter**: The inline filter chip control (`Refined` vs. `All`) inside `By Round` mode of `Left Navigation Sidebar` (`RG-1`) that defaults to rounds with refinements while allowing one-click inspection of zero-defect clean audit rounds.
- **Work Item**: One command with its working directory, inherited environment, label, and time limit, submitted to a queue and executed by its own detached runner process.
- **Test-Time Queue**: The machine-local, one-slot, first-in-first-out `test` queue shared by every local `auto-refine` session across all agent runtimes on one host, bypassed only when test-time execution runs on an external worker with verified whole-host `exclusive` isolation.
- **Merge Queue**: A one-slot, first-in-first-out queue (`merge-<hash>`) serializing fast-forward landings onto one target repository and branch.
- **Whole-Host Exclusive Isolation**: The external execution admission guarantee (`isolation: "exclusive"`) that locks an entire external worker host, excludes the local control host, and enforces live CPU (`cpu_busy_pct < 35%`), memory, thermal, and `ci-idle` telemetry checks.
- **Audit Plan Path Rebase**: The zero-`ffmpeg`, unqueued host-side path relocation pass (`prepare_audit_jobs.py --rebase-only`) that rewrites guest absolute paths inside an extracted `audit_plan.json` onto the host repository's `run-<N>/` directory and verifies every sliced PNG exists on disk.

## Identifier Prefixes

- `DC`: Project design and workflow decision entries logged in `docs/decisions.md`.
- `RO`: Re-prompt avoidance option identifiers for macOS screen recording permissions.
- `CK`: Setup and preflight check stages in `auto-refine` target configuration.
- `RL`: Release milestone scopes tracked in `docs/engineering-backlog.md`.
- `US`: User stories under `docs/user-stories/`.
- `RG`: Named comparison report and DevServer hub layout regions (`RG-1` through `RG-6`) under `docs/ux/`.
- `UX`: User experience specifications under `docs/ux/`.
- `AR`: Architecture components and contracts under `docs/arch/`.
- `AC`: Acceptance criteria under `docs/acceptance/`.
