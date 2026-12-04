# Decisions

1. [User] The skill suggests ways to avoid the macOS 30-day Screen Recording
   re-prompt and never runs them. (2026-12-02)
   - The user's words: "The skill should not execute any operation to stop the
     macOS 30-day screen recording re-prompt. Instead it gives suggestions. How
     to implement those operations should be inline in execution, in the disk,
     in the suggestions and we just provide options in the skill."
   - Refines: the `[!IMPORTANT]` note in Step 2 item 4 of
     `core/prompts/auto-refine.skill.md`.
2. [Agent, taken under the standing default] The suggested options are a daily
   keep-warm launchd agent (`local`, `physical-mac`), a base-image refresh
   before day 30 (`isolated-vm`), and an MDM Restrictions profile (MDM-enrolled
   Macs only). Editing replayd's `ScreenCaptureApprovals.plist` is not offered.
   (2026-12-02)
   - Refines: decision 1.
3. [Agent, taken under the standing default] The agent never clicks **Allow**
   on the macOS Screen Recording dialog for the user; it asks the user and
   waits. (2026-12-02)
   - Refines: decision 1.
4. [User] Writing a far-future date into replayd's `ScreenCaptureApprovals.plist`
   is offered as option `RO-4`. (2026-12-02)
   - The user's words: "This is how we implement it in our virtualization images
     and it works. It works on macOS 26 and 27." and "I can just make it work
     with this approach so why not add this as an option?"
   - Refines: decision 2, which left this option out.
5. [Agent, taken by the user on 2026-12-02] The skill briefs and offers the `RO`
   options whenever preparing a VM image or changing `macos_execution_mode` /
   `vm_target` (not only when local config was previously empty), popping up a
   concise option picker during interactive VM setup and copying only the
   chosen option's steps while keeping `doctor == 0` playtest runs
   non-blocking.
   - Refines: decisions 1 and 4.
6. [Agent, taken under the standing default] Expand macOS accessibility
   discovery and playtest execution to cover `AXMenuBar` / `AXMenuItem`
   shortcuts, `AXMain` / `AXFocused` / `AXFocusedUIElement` focus attributes,
   standard desktop keyboard ergonomics (`Cmd+,`, `Cmd+W`, `Esc`, `Return`,
   `Space`, `Tab` / `Shift+Tab`, arrow keys), and `visual-auditor` checks for
   focus ring visibility/clipping and active/inactive desktop window scene
   context. (2026-12-03)
   - Refines: `core/references/exploration-path-discovery.md`,
     `core/prompts/auto-refine.skill.md`, `core/prompts/ui-capture.skill.md`,
     and `core/prompts/visual-auditor.body.md`.
7. [Agent, taken under the standing default] Resolved engineering backlog items 2
   and 5 alongside auto-creating `.auto-refine/.gitignore` (`*`), and shipped
   `RL-2` macOS recorder lifecycle and setup capabilities (`US-7` VM decline
   persistence, `US-8` per-OS target isolation, `US-9` `uninstall-recorder`,
   `US-10` non-blocking `check-update`, `US-17` VNC console guidance boundary,
   `US-22` `check-probe-compat`, `US-23` `rank-images`, and `US-28` tagged
   signing/notarization release workflow). (2026-12-03)
   - Refines: `core/probes/ios/AutoRefineContinuityProbe.m`,
     `core/scripts/prepare_audit_jobs.py`, `core/scripts/refine_controller.py`,
     `core/scripts/record_ios_probe.py`, `core/scripts/record_macos_probe.py`,
     `core/prompts/auto-refine.skill.md`, `core/references/macos-vm-setup.md`,
     `.github/workflows/release-macos-recorder.yml`, and `docs/engineering-backlog.md`.

8. [User] Replace `Whole-Path Overview` with `Entrance Overview`, move
   `Exploration Steps` to a rightmost desktop panel, and add an `Exploration
   Steps` menu button to the right of Session Overview and the theme toggle on
   the mobile topbar. (2026-12-03)
   - The user's words (2026-12-03): "Whole Path Overview is not scientific...
     you only need fixed issues. If you want a global preview, there should
     only be one frame showing what the entrance of this scene looks like, or a
     comparison only if entrance optimization changed it — that is Entrance
     Overview, not Whole Path Overview. Place Exploration Steps in the
     rightmost panel on desktop, and on mobile add a menu to the right of
     Session Overview and theme toggle that opens Exploration Steps."
   - Refines: `core/scripts/build_report.py` and
     `core/references/comparison-report.md`.
9. [User] Bound desktop screenshot and video display dimensions by both the
   recorded device's physical dimensions and the remaining available width and
   height of the center review stage after subtracting left and right columns.
   (2026-12-03)
   - The user's words (2026-12-03): "On desktop, phone screenshots and videos
     are too big; I want them to match their own physical dimensions if Web
     techniques plus recording-time metadata can achieve it... Still need to
     account for viewer display size — for instance, viewing 13-inch /
     12.9-inch iPad Pro results on a 13-inch MacBook leaves only the remaining
     space between the left and right panels."
   - Refines: `core/scripts/record_ios_probe.py`,
     `core/scripts/build_report.py`, and
     `core/references/comparison-report.md`.
10. [Agent, taken by the user on 2026-12-03] Dock all three columns by default
    on wide desktop viewports (`>= 1280px` when center stage space is
    sufficient), and auto-collapse the right `Exploration Steps` panel into a
    topbar-triggered slide-over drawer on narrow desktop viewports (`< 1280px`)
    or when wide tablet/desktop media would crowd the center stage, with manual
    collapse and expand available at all desktop widths.
    - Refines: decisions 8 and 9.
11. [Agent, taken by the user on 2026-12-03] Compute the desktop physical-size
    upper bound using a default Apple Retina desktop density (`110 CSS px/in`)
    paired with a one-time per-display calibration control persisted in
    `localStorage` (keyed by screen resolution and `devicePixelRatio`) for
    exact 1:1 physical matching.
    - Refines: decision 9.
12. [Agent, taken by the user on 2026-12-03] `Entrance Overview` inspects
    pixel differences between baseline and final entrance frames: render a
    single scene-preview image without comparison controls when unchanged or
    when only one snapshot exists, and render a Before/After comparison only
    when the entrance screen itself visually changed.
    - Refines: decision 8.
13. [Agent, taken under the standing default] In `All Issues` mode on desktop
    and mobile, populate the `Exploration Steps` panel/drawer with the selected
    defect's parent exploration path steps and highlight the step matching
    `defect.step_index`. (2026-12-03)
    - Refines: decision 8.
14. [Agent, taken under the standing default] Complete `RL-2` cluster migration
    scope isolation and multi-node image sync/drift auditing and lease host
    filtering (`US-15`, `US-16`) across `record_macos_probe.py`,
    `auto-refine.skill.md`, and `macos-vm-setup.md`, and finish the remaining
    engineering backlog refinements across `extract_frames.py`,
    `prepare_audit_jobs.py`, `archive_wave.py`, `refine_controller.py`, and
    `record_ios_probe.py`. (2026-12-03)
    - Refines: `core/scripts/record_macos_probe.py`,
      `core/prompts/auto-refine.skill.md`,
      `core/references/macos-vm-setup.md`,
      `core/scripts/extract_frames.py`,
      `core/scripts/prepare_audit_jobs.py`,
      `core/scripts/archive_wave.py`,
      `core/scripts/refine_controller.py`,
      `core/scripts/record_ios_probe.py`, and
      `docs/engineering-backlog.md`.
15. [User] Fix three comparison report interaction defects: restore desktop
    `Wipe Slider` center-handle scrubbing (`ew-resize` hit-testing without
    triggering the Lightbox magnifier or browser image drag), upgrade the
    Lightbox presentation with smooth zoom-in/zoom-out image transitions from
    and back to the clicked source image, and lock underlying page scrolling
    on mobile whenever the `Exploration Steps` drawer is open. (2026-12-03)
    - The user's words (2026-12-03): "In the report page generated by
      Auto Refine, the middle adjustment handle of the wipe slider on desktop
      cannot be adjusted; instead, it becomes a Lightbox magnifier — clarify the
      layering relationship. Also the Lightbox popup is ugly and lacks
      animation... And on mobile, when the right Exploration Steps panel opens,
      can we prevent the underlying content behind it from scrolling? When
      Exploration Steps has few steps, trying to scroll drags the background
      content instead, which feels awkward."
    - Refines: `core/scripts/build_report.py`,
      `docs/ux/comparison-report/workbench-shell.md`,
      `docs/ux/comparison-report/physical-media-stage.md`,
      `docs/arch/report-pipeline.md`, and
      `docs/acceptance/report-reviewer.acceptance`.
16. [User] Extract `tests/` out of the public `auto-refine` repository into a
    standalone private companion repository at
    `/Users/wezzard/Artifacts/Repositories/com.github/WeZZard/auto-refine-tests`
    (`WeZZard/auto-refine-tests`). (2026-12-03)
    - The user's words (2026-12-03): "Process AutoRefine by stripping out its test cases into a private repository under `/Users/wezzard/Artifacts/Repositories/com.github/WeZZard/auto-refine-tests`, and make it a private GitHub repository."
    - Refines: `README.md`, `.github/workflows/release-macos-recorder.yml`,
      and `tests/`.
17. [User] Simplify macOS recorder GitHub Actions release credentials by
    auto-extracting the `Developer ID Application` signing identity and
    `10`-character `Team ID` directly from the `.p12` certificate inside an
    isolated temporary keychain, making the `.p12` passphrase optional,
    supporting both Apple ID App-Specific Password and App Store Connect `.p8`
    API Key notarization, and supporting a single bundled
    `APPLE_RELEASE_CREDENTIALS` secret provisioned via
    `tools/setup_release_secrets.py`. (2026-12-03)
    - The user's words (2026-12-03): "Can that be simplified a bit? The Secrets
      all come from my Apple Developer account, so why are there two sets — Sign
      Cert and Notary? Okay, and tell me how to operate it — how to export the
      certificate from this machine and what steps to take."
    - Refines: `.github/workflows/release-macos-recorder.yml`,
      `core/scripts/build_macos_probe.py`, and
      `tools/setup_release_secrets.py`.
