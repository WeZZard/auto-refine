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
