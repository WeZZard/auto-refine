# Architecture: Offline Comparison Report Pipeline

## AR-1: Device Display Profile Capture and Fallback Resolution

```mermaid
flowchart TD
    R["record_ios_probe.py"] -->|"simctl devicetype capabilities.plist"| M["recording_meta.json (device_display)"]
    M --> B["build_report.py (_resolve_session_display_profile)"]
    U["Legacy UDID lookup"] --> B
    D["Pixel resolution table fallback"] --> B
    B --> J["MODEL.device_display + per-asset frame_size"]
```

- `record_ios_probe.resolve_simulator_display_profile(udid)` queries `xcrun simctl list devices -j`, resolves `deviceTypeIdentifier` from `xcrun simctl list devicetypes -j`, and parses `Contents/Resources/capabilities.plist` (`ScreenDimensionsCapability`: `main-screen-width`, `main-screen-height`, `main-screen-scale`, `main-screen-pitch`).
- It emits `device_display` containing `device_name`, `device_type_id`, `width_px`, `height_px`, `scale`, `ppi`, `physical_width_mm`, `physical_height_mm`, and `form_factor` (`phone`, `tablet`, or `desktop`) into `recording_meta.json` without failing if simulator lookup is unavailable.
- `build_report.py` prefers `recording_meta.json["device_display"]` found across session cases/runs, falls back to live `udid` resolution, and finally infers PPI and physical millimeter bounds from common iOS, iPadOS, and macOS pixel dimensions.
- Every packaged image asset carries `frame_size: [w, h]`, and packaged videos carry `video_size` / `compare_video_size` when available.

## AR-2: Entrance Frame Visual Difference Classifier

- `build_report._frames_visually_differ(before_path, after_path)` returns `False` when only one frame is present or when both files are byte-identical.
- Otherwise it decodes downscaled `120xH` RGB frames via `ffmpeg`, counts grid cells whose channel L1 delta exceeds `36`, ignores top `4%` status-bar-only changes when the lower `96%` of the screen is unchanged, and sets `entrance_changed = True` when changed-cell coverage reaches `>= 0.005` (`0.5%`).
- When `ffmpeg` is unavailable, `_frames_visually_differ` returns `True` only when raw bytes or probed dimensions differ, preserving zero-dependency degradation.

## AR-3: Client-Side Responsive Workbench and Dual-Bound Sizing

- A `ResizeObserver` on `.stage-pane` and `#stage-review-content` paired with `window.resize` re-evaluates `syncResponsiveStepsLayout()` and `applyPhysicalMediaBounds()`.
- Each `.media-frame`, `.wipe-stage`, `.entrance-single-wrap`, and `.video-canvas-wrap` carries `data-media-w` and `data-media-h` attributes so pure DOM math computes exact clamped CSS pixel bounds before `syncAllWipeStages()` updates wipe overlay widths.
- `openZoom(src, annotations, side, caption, scopeKey, opts)` accepts `{ sourceEl, pair }` context, seeds `fitLightboxImage(hintW, hintH)` immediately from decoded DOM image dimensions, toggles `#lightbox-side-switch`, and drives FLIP shared-element open/close transforms alongside `.lightbox.hidden` opacity/visibility transitions (`display: flex !important; opacity: 0; visibility: hidden; pointer-events: none`) so `.hidden` remains synchronous on close.
- `syncOverlayScrollLock()` paired with `wireOverlayScrollContainment()` tracks `window.scrollY` before applying `body.drawer-scroll-lock` on mobile drawer/modal presentation, suppresses background scroll chaining on `#drawer-backdrop` and non-overflowing `#steps-drawer` / `#nav-drawer` panels while allowing internal list scrolling when items overflow, and restores exact `window.scrollY` on close.
