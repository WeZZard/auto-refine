# UX-5: Single-Rooted Exploration Map Graph and Legend

## Node Visual Rules

- **Root Screen Treatment (`is_root == true`)**: Render a `4px` left accent bar (`var(--route)`) and a compact top-left `ROOT` micro-label inside the `196x58` node card so it never collides with the active blue dot at `(x + w - 13, y + 17)`.
- **Node Title and Summary**: Truncate titles cleanly with a trailing ellipsis (`...`) when exceeding card width, expose the full title via an SVG `<title>` element, and render `${defect_summary} · ${path_count} paths` (singular `path` when `1`) in the secondary line.

## Orthogonal Edge Styling and Suppression

```mermaid
flowchart LR
    R["root_screen (Layer 0)"] -->|"transition: solid Bezier + filled arrow"| A["screen_a"]
    A -->|"transition: solid Bezier + filled arrow"| B["screen_b"]
    B -.->|"reversed: top-arch dotted (2.5 3.5) amber"| A
    R -.->|"direct_entry: dashed (7 4) + hollow arrow (only when unreached by solid)"| C["screen_c"]
```

- **Solid Transitions (`edge_kind == "transition"`, `reversed == false`)**: Solid Bezier curve with filled directional arrow marker.
- **Dashed Direct-Entry Bridges (`edge_kind == "direct_entry"`, `reversed == false`)**: Long-dashed (`stroke-dasharray="7 4"`) forward Bezier curve with hollow directional arrow marker, emitted only when `entry_screen` is outside the solid-edge forward-reachable set from `root_screen` (and minimized to source SCCs of the remaining non-solid subgraph). When a `direct_entry` path is selected and its dashed bridge is rendered, highlight both the bridge and `root_screen` as active context.
- **Return and Self-Loop Edges (`reversed == true` or `edge_kind == "self_loop"`)**: Top-arch dotted curve (`stroke-dasharray="2.5 3.5"`) using return-edge stroke (`--return-edge`) and matching marker; self-loops are deduplicated one per screen node.

## Legend Placement and Multi-Path Click Cycling

- **Fullscreen-Only Legend (`.map-legend-float`)**: Render a compact three-item legend (`Transition`, `Direct Entry`, `Return / Loop`) inside `#map-viewport` when in fullscreen mode; hide `.map-legend-float` when `.map-view.pip` is active or viewport width is `<= 520px`.
- **Ranked Node Click Cycling**: Each node carries a pre-ranked `path_ids` list ordered by: (1) paths with defects on `sid`, (2) paths where `focus_screen == sid`, (3) paths ending at `sid` (`steps[-1].to_screen == sid`), and (4) remaining paths traversing `sid`. Clicking a node selects the first ranked path when the current `selectedPathId` is not on that node, or advances to the next path in `node.path_ids` on consecutive clicks.
- **Lazy Drag-Threshold Pointer Capture (`#map-viewport`)**: The map viewport MUST NOT call `setPointerCapture` on single-pointer `pointerdown`; instead, it tracks `pointermove`, `pointerup`, and `pointercancel` on `window` and activates pointer capture only after single-pointer displacement reaches at least `6px` or a two-pointer pinch begins, ensuring real mouse and touch clicks deliver `click` events directly to `.map-node` targets while pan drags never fire node clicks.

## Mobile Native-Map Gestures and Screen Inspector Sheet

- **Report-Matched Mobile Chrome (`<= 700px` or coarse landscape `<= 500px`)**: The mobile `.map-toolbar` matches `.mobile-topbar` (`50px` translucent frosted bar with `1px solid var(--hairline)` bottom rule), displaying `Exploration Map` (`15px`, `650` weight) alongside a quiet screen/path counter (`#map-mobile-meta`) and a tactile `.btn.icon-btn` legend toggle (`#map-mobile-legend-btn`) that opens a compact `#map-mobile-legend-popover` card; `#map-path-select` remains synced in the DOM while hidden visually on mobile.
- **Drafting Dot-Matrix Canvas and Architectural Node Frame**: `#map-viewport` renders a subtle `1px` `var(--hairline-strong)` dot grid (`24px` spacing) whose `background-position` tracks `(tx, ty)` so panning and inertial coasting have immediate spatial texture. A selected `.map-node` on mobile renders an architectural double-hairline frame (`var(--ink)` outer offset hairline + `1.8px` inner stroke on `var(--thumb-bg)`) rather than a neon halo.
- **Docked Screen Inspector Sheet (`#map-node-sheet`)**: Tapping a `.map-node` on mobile keeps `#map-view` open and presents a compact frosted surface (`--surface` at `94%` + `blur(16px)`, `1px solid var(--hairline-strong)`, `12px` radius) docked `12px` above `.mobile-dock`, showing a `.micro-label` kicker (`ROOT SCREEN` or `SCREEN · PATH k OF n`), screen title, `.meta-row`, active route strip (`border-left: 2px solid var(--route)`), and tactile `.btn` actions (`#map-sheet-focus`, `#map-sheet-cycle` when multiple paths exist, and `#map-sheet-open` styled with high-contrast `.btn-ink` `background: var(--ink); color: var(--bg)`).
- **Mobile Gesture Physics and Interruptibility**:
  - Touch single-tap actions on `.map-node` and empty `#map-viewport` use UIKit-style failure-dependency disambiguation (`require(toFail:)`): after Tap 1 lifts with `< 6px` displacement, the single-tap commit waits `240ms` (`DBL_TAP_MS`) for a potential double-tap to fail, while `.map-node.map-node-pressing` gives immediate `0ms` visual press feedback during touch contact.
  - When `240ms` elapses without a compatible second tap, single-tapping a `.map-node` selects the screen and shows `#map-node-sheet` (or cycles to the next ranked path if already selected), and single-tapping empty canvas dismisses `#map-node-sheet` and `#map-mobile-legend-popover`.
  - When a compatible second `pointerdown` arrives within `240ms` and `32px` on the same target (`screenId`), the pending single-tap timer is cancelled immediately before executing, so double-tapping a `.map-node` focuses/resets cleanly without popping open `#map-node-sheet` or cycling paths on Tap 1, and double-tapping or one-thumb drag-zooming empty canvas never dismisses an open `#map-node-sheet`.
  - A two-finger pinch, `pointercancel`, or closing the map cancels any pending single-tap without committing, whereas a second tap outside `32px` or on a different `.map-node` fails double-tap early by flushing the prior pending tap immediately and tracking the new touch as Tap 1.
  - Dedicated UI buttons in `.map-toolbar`, `.mobile-dock`, and `#map-node-sheet` (`Open Path ->`, `Next Path`, `Focus`, `+`, `-`, `Close`) bypass the disambiguation timer and execute with `0ms` latency.
  - Double-tapping (`<= 240ms`, `<= 32px`) a `.map-node` keeps `#map-view` open and smoothly animates (`260ms` cubic-out) to center the node in the unobstructed viewport at readable focus scale (`~1.35x`), or animates back to Fit when already focused on that node.
  - Double-tapping empty map canvas smoothly animates `~2.0x` zoom anchored at the tap point, or animates back to Fit when already zoomed past `1.35 * fitScale` (also available via `dblclick` on desktop empty canvas).
  - Holding and dragging vertically (`>= 6px`) on the second tap performs continuous one-thumb zoom around the tap anchor (`startScale * exp(dy * 0.0085)`).
  - Flick panning samples recent pointer velocity (`85ms` window) and coasts smoothly with exponential friction (`0.92` per `16ms`) inside soft viewport bounds, halting immediately on any `pointerdown`, `wheel`, or button input.
  - Desktop mouse (`isDesktop() === true` with `pointerType === 'mouse'`) preserves immediate `0ms` single-click path cycling in PiP and single-click `fullscreen -> pip` navigation.
- **Browser Visual-Viewport Zoom Isolation**:
  - The Exploration Map canvas subtree (`.map-view`, `.map-viewport`, `.map-stage-transform`, `#exploration-svg`, and `#exploration-svg *`) explicitly declares `touch-action: none` so SVG targets never inherit browser double-tap smart-zoom defaults.
  - The surrounding map chrome (`.map-toolbar`, `.mobile-dock`, `.map-node-sheet`, `.map-mobile-legend-popover`, and their descendants) explicitly declares `touch-action: manipulation` so rapid button taps remain responsive without triggering browser page zoom.
  - Mobile fullscreen map mode applies `body.map-fullscreen-open` (`overflow: hidden; overscroll-behavior: none;`) and cancels browser default `touchend` (for non-control targets), `touchmove`, `dblclick`, and Safari `gesture*` events on `#map-view` and `#mobile-dock`, ensuring `.map-toolbar` and `.mobile-dock` remain locked at `visualViewport.scale === 1.0` while double-tapping zooms only `#map-stage-transform`.
