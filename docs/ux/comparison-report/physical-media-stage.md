# UX-3: Physical Media Stage and Calibration Modal

## Dual-Bound Sizing Rule

- For any screenshot, wipe stage, side-by-side frame pair, or stitched comparison video rendered inside desktop `RG-2`:
  1. Resolve the captured asset's natural CSS pixel dimensions `(W_phys, H_phys)` by multiplying its real millimeter dimensions `(w_mm, h_mm)` by the viewer display density `px_per_in / 25.4`.
  2. When comparing a single image or vertical wipe slider, measure remaining stage container space `(W_avail, H_avail)` and compute `s = min(1.0, W_avail / W_phys, H_avail / H_phys)`.
  3. When rendering two images side by side, split `W_avail` across both columns (`W_col = (W_avail - gap) / 2`) so each side respects `min(1.0, W_col / W_phys, H_avail / H_phys)`.
  4. When rendering a stitched `compare.mp4` video, scale total video width using `W_phys_total = W_phys_one / before_w` clamped by `W_avail` and `H_avail`.
  5. When inspecting a frame captured in landscape orientation on a portrait device profile, swap `(w_mm, h_mm)` to match `(w_px, h_px)`.

## Per-Display Calibration Controls

- The left sidebar header includes a compact display calibration button (`#display-cal-btn`) that opens `#calibration-modal`.
- `#calibration-modal` lets the reviewer pick common Apple display presets (`13" / 14" / 16" MacBook`, `24" / 27" / 32" External`), drag a standard `85.60 mm` ID-1 card calibration slider, or toggle between `Physical Bounded` (default) and `Fit Stage Width`.
- Calibration values are persisted in `localStorage` under a key derived from `screen.width`, `screen.height`, and `window.devicePixelRatio` so multi-monitor setups retain distinct calibrations per display.

## Wipe Slider Layering & Interactive Scrubbing

- `.wipe-stage` establishes an explicit interactive layer stack so center-handle scrubbing never collides with Lightbox click-to-zoom or native browser image dragging:
  1. `img.base-img` (`z-index: 1`, `draggable="false"`, `-webkit-user-drag: none`, `cursor: zoom-in`).
  2. `.ann-layer` (`z-index: 3`, `pointer-events: none`).
  3. `.wipe-overlay` (`z-index: 5`, `pointer-events: none`, containing `draggable="false"` overlay image).
  4. `.wipe-divider` (`z-index: 12`, `width: 32px` centered via `margin-left: -16px`, `pointer-events: auto`, `cursor: ew-resize`, `touch-action: none`) rendering the `1.5px` split hairline (`::before`) and `32px` circular `↔` knob (`::after`).
- Starting a pointer interaction inside `.wipe-divider` immediately enters active scrub mode (`.wipe-stage.is-scrubbing`) without triggering `openZoom()`, while clicking left or right of the divider corridor opens the Lightbox for the corresponding `Before` or `After` side.

## Frosted Translucent Lightbox & Shared-Element Transition

- `#lightbox` renders over a translucent frosted scrim (`rgba(12, 12, 16, 0.76)` with `backdrop-filter: blur(22px) saturate(135%)`) paired with floating frosted header and zoom HUD pills (keeping top/bottom bars visually lightweight rather than opaque blocks).
- Opening `#lightbox` from a thumbnail or `.wipe-stage` passes `sourceEl` and optional `pair` context into `openZoom()`, seeding natural dimensions from the already-decoded thumbnail and animating `#lightbox-transform` via FLIP spring math from `sourceEl`'s viewport rectangle into the fitted center stage (and reversing smoothly back toward `sourceEl` on close unless `prefers-reduced-motion` is enabled).
- When opened from a Before/After comparison pair, the Lightbox header exposes `#lightbox-side-switch` (`Before` / `After`) so reviewers can toggle variants in place while preserving zoom `scale`, `tx`, and `ty`.
