# Glossary

## Terms

- **Entrance Overview**: The per-path visual context section showing what the entry screen of an exploration path looks like, displaying a single frame when visually unchanged or a Before/After comparison when the entrance screen changed.
- **Exploration Steps Panel**: The dedicated rightmost desktop workbench column (and slide-over drawer on narrow desktop or mobile viewports) that lists the ordered navigation steps of the active path or active defect.
- **Physical Size Bound**: The natural CSS pixel width and height corresponding to a captured device's real millimeter screen dimensions under the viewer display's CSS pixel density.
- **Dual-Bound Media Scaling**: The sizing rule that scales screenshots and comparison videos by `min(1.0, W_avail / W_phys, H_avail / H_phys)` so media never exceeds its physical size or the remaining available stage dimensions.
- **Display Calibration**: A one-time per-display browser setting stored in `localStorage` under screen geometry keys to map CSS pixels to real millimeters on the reviewer's monitor.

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
