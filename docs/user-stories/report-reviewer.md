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
