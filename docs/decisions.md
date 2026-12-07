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
18. [User] Enforce an unconditional single-rooted Exploration Map contract
    anchored at an explicit `root_screen` across `exploration_map.py`,
    `build_report.py`, skill prompts, and companion test fixtures; represent
    non-root test launches with dashed `direct_entry` links from `root_screen`
    to `entry_screen` and automatically omit those dashed links once a solid
    navigation path from `root_screen` reaches `entry_screen`. (2026-12-03)
    - The user's words (2026-12-03): "Why isn't this exploration map a
      single-rooted graph? In principle it should be a single-rooted graph,
      because our app has only one launch screen." / "Overall, the effect I
      want is single-rooted. However, sometimes our test does not start from
      this root scene. In that case, from the root scene to the parent scene
      of the scene under test, it can be expressed with a dashed line in
      between." / "Option B: unconditional strict validation (error directly in
      init, upsert-path, build_report) and adapt existing synthetic fixtures in
      auto-refine-tests." / "Accept this recommendation."
    - Refines: `core/scripts/exploration_map.py`,
      `core/scripts/build_report.py`, `core/scripts/serve_reports.py`,
      `core/references/exploration-path-discovery.md`,
      `core/references/comparison-report.md`,
      `core/prompts/auto-refine.skill.md`, `docs/intents.md`, `docs/glossory.md`,
      `docs/ux/`, `docs/arch/`, and `docs/acceptance/`.
19. [Agent, taken by the user on 2026-12-03] Adopt all six architecture review
    refinements (`F-01` through `F-13`): decouple `entry_screen` from
    `focus_screen` for `Entrance Overview`, allow partial path metadata updates
    and mid-path closure validation, add `delete-screen` and `delete-path`,
    preserve solid-before-dashed DFS ordering and `self_loops` deduplication,
    cycle map node clicks across ranked paths with fullscreen-only edge legends,
    and keep `serve_reports.py` tolerant read-only with fixed fallback counters.
    (2026-12-03)
    - The user's words (2026-12-03): "Accept this recommendation."
    - Refines: `core/scripts/exploration_map.py`,
      `core/scripts/build_report.py`, `core/scripts/serve_reports.py`,
      `core/references/exploration-path-discovery.md`,
      `core/references/comparison-report.md`, and
      `core/prompts/auto-refine.skill.md`.
20. [User] Replace the dual-column `Before` / `After` defect text blocks and
    inline `Fix Summary` with a single bullet-point `What Changed` section
    authored by the LLM in concise, grammatically complete, plain-language
    sentences using standard UI terminology in Change-First, Condition-After
    clause order; move `Fix Summary` and `Changed Files` into a collapsed-by-default
    `Implementation Details` disclosure; enforce CLI write-time copy hygiene
    guardrails; and hide unlabelled auto-generated `Pixel diff #N` chips
    beneath the media stage while keeping the toolbar `Pixel Diff` overlay
    toggle. (2026-12-04)
    - The user's words (2026-12-04): "When the agent is checking pieces of
      materials, which one is before the modification and which one is after
      the modification, then what should the note be? The note should be the
      description of the modification, right?" / "(Recommended) Hide the
      unlabelled 'Pixel diff #1 / #2' bottom chip row and keep only the Pixel
      Diff toggle in the toolbar (show only AI Audit callouts with real
      semantic labels in the bottom row)." / "We can give instructions that it
      must use bullet points, and the description must be concise,
      grammatically complete, use standard terminology. Simple and plain
      language." / "There should be a standard for writing What Changed: the
      first clause states what actually changed, and the condition comes
      afterward." / "OK, go ahead with this design. I prefer Option 1."
    - Refines: `core/scripts/exploration_map.py`,
      `core/scripts/build_report.py`,
      `core/references/comparison-report.md`,
      `core/prompts/auto-refine.skill.md`, `docs/intents.md`,
      `docs/glossory.md`, `docs/user-stories/`, `docs/ux/`, `docs/arch/`, and
      `docs/acceptance/`.
21. [User] Redesign the mobile Exploration Map interaction model and visual
    chrome to behave like a native mobile map and photo canvas (single-tap
    in-map screen selection with a docked inspector sheet, double-tap node
    focus/reset and canvas zoom/reset, one-thumb double-tap-drag zoom, and
    interruptible inertial panning) while matching the report page's quiet
    stone/zinc visual language (`--bg`, `--surface`, `--hairline-strong`,
    tactile `.btn` bevels, `.micro-label`, `.status-dot`, and `--ink` primary
    action styling rather than generic accent pills). (2026-12-04)
    - The user's words (2026-12-04): "The exploration map still has issues on
      mobile. Its experience does not feel like a real map. For example, double
      tap does not focus; if you double tap an item on the map, it navigates
      directly to that item without giving you a chance to double tap. Model
      the mobile exploration map experience after Photos, Google Maps, or Apple
      Maps." / "I think the interaction design is great, go ahead with this.
      However, the overall visual design feels sloppy; redesign it using the
      be-creative skill so it matches the original report page's UI design
      style."
    - Refines: `core/scripts/build_report.py`,
      `core/references/comparison-report.md`, `docs/intents.md`,
      `docs/glossory.md`, `docs/user-stories/`, `docs/ux/`, `docs/arch/`, and
      `docs/acceptance/`.
22. [User] Isolate browser visual-viewport zoom on the Exploration Map so double-tapping the map canvas, screen nodes, inspector sheet, or map chrome at initial page scale `1.0` zooms only the map canvas content (`#map-stage-transform`) and never zooms or shifts the outer map navigation bar (`.map-toolbar`), bottom dock (`.mobile-dock`), or page `visualViewport`. (2026-12-04)
    - The user's words (2026-12-04, translated from Chinese): "I found a bug: when I first enter and the whole page zoom is 1.0, when I double tap this map, the outer navigation bar (the navigation bar of the whole map) also zooms. That is a bug. Double tapping should only zoom the map content itself."
    - Refines: `core/scripts/build_report.py`,
      `core/references/comparison-report.md`, `docs/intents.md`,
      `docs/ux/comparison-report/exploration-map.md`,
      `docs/arch/report-pipeline.md`, and
      `docs/acceptance/report-reviewer.acceptance`.
24. [Agent, taken under the standing default] Guard Core Animation
    `presentationLayer`, `convertTime:toLayer:`, layer-property hashing, and
    `CAGradientLayer.locations` inspections with Objective-C `@try/@catch`
    and element type checks across both `AutoRefineContinuityProbe.m` and
    `AutoRefineMacContinuityProbe.m` after confirming a pre-fix reproducer on
    both macOS and iOS Simulator (`AR-12`, `AC-22`). (2026-12-04)
    - The user's words (2026-12-04, translated from Chinese): "You can focus directly on the Auto Refine tool itself." / "The fix plan should include how to verify your fix succeeds, which means the reproducer should already be out before the fix." (approved `probe-presentation-layer-fix-plan.md`).
    - Refines: `core/probes/ios/AutoRefineContinuityProbe.m`,
      `core/probes/macos/AutoRefineMacContinuityProbe.m`,
      `docs/arch/cluster-and-pipeline.md`, and
      `docs/acceptance/vm-maintainer.acceptance`.
23. [User] Use iOS UIKit-style failure-dependency gesture disambiguation (`require(toFail:)`) on the Exploration Map so touch single-tap actions are deferred by the double-tap recognition window (`240ms`) and cancelled immediately when a second tap, one-thumb drag zoom, or two-finger pinch begins, while dedicated UI buttons keep `0ms` click latency. (2026-12-04)
    - The user's words (2026-12-04): "I think you didn't handle the conflicts between double tap and single tap correctly. If you want to handle the conflict resolution between double tap and single tap, you need to delay the trigger time of the single tap and use the max duration of the double tap as the delayed time of the single tap. That is how iOS implements the resolution mechanism between single tap and double tap..." / "Yep, go on."
    - Refines: `core/scripts/build_report.py`,
      `core/references/comparison-report.md`, `docs/intents.md`,
      `docs/ux/comparison-report/exploration-map.md`,
      `docs/arch/report-pipeline.md`, and
      `docs/acceptance/report-reviewer.acceptance`.
24. [Agent, taken under the standing default] Guard Core Animation
    `presentationLayer`, `convertTime:toLayer:`, layer-property hashing, and
    `CAGradientLayer.locations` inspections with Objective-C `@try/@catch`
    and element type checks across both `AutoRefineContinuityProbe.m` and
    `AutoRefineMacContinuityProbe.m` after confirming a pre-fix reproducer on
    both macOS and iOS Simulator (`AR-12`, `AC-22`). (2026-12-04)
    - The user's words (2026-12-04, translated from Chinese): "You can focus directly on the Auto Refine tool itself." / "The fix plan should include how to verify your fix succeeds, which means the reproducer should already be out before the fix." (approved `probe-presentation-layer-fix-plan.md`).
    - Refines: `core/probes/ios/AutoRefineContinuityProbe.m`,
      `core/probes/macos/AutoRefineMacContinuityProbe.m`,
      `docs/arch/cluster-and-pipeline.md`, and
      `docs/acceptance/vm-maintainer.acceptance`.
25. [User] Simplify `core/prompts/auto-refine.skill.md` so generated `SKILL.md`
    bundles remain compact and pass strict validation across all platforms
    without losing any functionality, correctness, or semantic meaning, by
    moving detailed runbooks into `core/references/`, abstracting deterministic
    multi-step workflows into fixed code, and tightening verbose phrasing
    (`US-39`, `AR-13`, `AC-23`). (2026-12-04)
    - The user's words (2026-12-04, translated from Chinese): "OK, without losing the functionality and correctness of this skill.md, you may simplify skill.md, including but not limited to: moving text to references, abstracting into fixed code, and using simpler phrasing itself. However, using simpler phrasing itself must strictly preserve the original semantics."
    - Refines: `core/prompts/auto-refine.skill.md`,
      `core/references/macos-vm-setup.md`,
      `core/references/continuity-probe.md`,
      `core/references/comparison-report.md`,
      `core/scripts/refine_controller.py`,
      `tools/build_plugins.py`, `docs/intents.md`, `docs/user-stories/`,
      `docs/arch/`, and `docs/acceptance/`.
26. [Agent, taken under the standing default] Enforce a `24,000`-byte UTF-8
    body ceiling (`SKILL_BODY_MAX_BYTES = 24000`) on every generated `SKILL.md`
    inside `tools/build_plugins.py`, and add backward-compatible
    `bootstrap-session` and `finalize-session` subcommands to
    `core/scripts/refine_controller.py` so multi-step session initialization
    and wrap-up execute deterministically (`AR-13`, `AC-23`). (2026-12-04)
    - Refines: `tools/build_plugins.py`,
      `core/scripts/refine_controller.py`,
      `docs/arch/cluster-and-pipeline.md`, and
      `docs/acceptance/vm-maintainer.acceptance`.
27. [User] Split outer AutoRefine skill invocations from inner refinement
    iterations so all iterations within one skill invocation share a single
    Exploration Map, the Report DevServer homepage lists all historical skill
    invocations leading into each invocation's Comparison Report page, and the
    Comparison Report lets reviewers focus on each iteration's isolated
    refinements and step between them with Up and Down arrow keys (`US-40`,
    `US-41`, `RG-6`, `UX-7`, `UX-8`, `AR-15`, `AC-24`, `AC-25`). (2026-12-05)
    - The user's words (2026-12-05): "This plugin implements `run`, meaning each
      invocation of the AutoRefine skill, not the iterations or, say, rounds
      inside each AutoRefine task. We need to split them up. We need to build
      the following add-ons: - For each AutoRefine skill invocation, the rounds
      just explore the app from the same baseline. Then we can just think the
      exploration map is roughly stable. We refine. We didn't remove functions
      and we didn't add functions so they can share the same exploration map. -
      We have to build the following navigations: when we come to the report
      DevServer homepage, we should see a list of all the historical other
      AutoRefine skill invocations. By clicking any one of these invocations, we
      just enter the same page, which is just the refine compare page. Inside
      that page we should have an opportunity to select to focus on what each
      run has refined. This should also consider keyboard navigation. We can
      just navigate between the isolated results for each iteration, each run,
      with keyboard up and down arrows. That's it. Currently the exploration map
      just shows the explorations of each round and I think that is okay."
    - Refines: `docs/intents.md`, `docs/glossory.md`, `docs/user-stories/`,
      `docs/ux/`, `docs/arch/`, `docs/acceptance/`,
      `core/scripts/exploration_map.py`, `core/scripts/refine_controller.py`,
      `core/scripts/build_report.py`, `core/scripts/serve_reports.py`,
      `core/references/comparison-report.md`, and
      `core/prompts/auto-refine.skill.md`.
28. [Agent, taken by the user on 2026-12-05] Label outer AutoRefine skill
    invocations `Sessions` on the Report DevServer homepage and back links and
    label inner iterations `Rounds` (`By Round`: `Round 1`, `Round 2`, ...)
    inside the Comparison Report, defaulting the `By Round` list filter to
    rounds with refinements (`Refined`) alongside a one-click `All` toggle that
    reveals zero-defect clean audit passes (`UX-7`, `UX-8`, `AC-24`, `AC-25`).
    - The user's words (2026-12-05): "I'll take your recommendations"
    - Agent's reading: Applies both recommended options presented in the HTML
      design preview (`Sessions + Rounds` labels and `Refined` default filter
      with `All` toggle).
    - Refines: decision 27.
29. [Agent, taken under the standing default] Reconstruct per-round provenance
    retroactively for existing completed sessions while preserving existing
    `.auto-refine/runs/<session_id>/` on-disk paths and `/runs/<session_id>/`
    HTTP routes (`AR-15`, `AC-24`, `AC-25`). (2026-12-05)
    - Refines: decisions 27 and 28, `docs/arch/report-pipeline.md`, and
      `docs/acceptance/report-reviewer.acceptance`.
30. [User] Discover external test execution capabilities openly at prompt time
    against a capability and whole-host exclusivity contract (`capabilities`
    plus `isolation: "exclusive"` with live telemetry, `ci-idle`, and
    control-host exclusion, without hardcoding any specific external provider
    in Python scripts), offload full test-time workloads (compilation,
    synchronized recording, frame slicing, and full regression tests) across
    `macos`, `ios`, and `ipados` to verified exclusive external workers so they
    bypass the local test queue, fall back immediately to local execution
    serialized through one built-in machine-local `test` queue whenever
    external resource isolation and exclusivity cannot be guaranteed, and
    serialize branch landings per `(repository, branch)` merge target (`US-42`,
    `US-43`, `AR-14`, `AR-16`, `AC-26`, `AC-27`). (2026-12-06)
    - The user's words (2026-12-06): "I deployed three AutoRefine tasks: -
      Focus on a Mac OS app - Focus on an iPhone app - Focus on an iPad app.
      These three tests are running on the same machine. During the tests there
      are some animation tests that are very sensitive to CPU usage. Since
      there are three tasks, sometimes the CPU usage is fully occupied by one
      task and another task can share limited CPU slices. The animation tasks
      failed but there were false negatives." / "Go with this design."
    - The user's words (2026-12-06, translated from Chinese): "AutoRefine is
      distributed as a standalone plugin, so we cannot assume every user has a
      multi-machine pool like ours... AutoRefine should not assume it executes
      tasks on a single machine; instead, it should discover external
      capabilities and relay test tasks to external systems... Do you plan to
      hardcode mcp-relay, or use the prompt to discover external capabilities?
      ... External capability discovery should also verify whether the external
      capability can ensure resource isolation and exclusivity. Refer to MCP
      Relay's latest capabilities design, and when discovering external
      capabilities, if an external capability cannot guarantee resource
      isolation, we run on the local machine instead."
    - Refines: `docs/intents.md`, `docs/glossory.md`, `docs/user-stories/`,
      `docs/arch/`, `docs/acceptance/`, `core/scripts/`, `core/references/`,
      and `core/prompts/`.
31. [Agent, taken by the user on 2026-12-06] When an external exclusive
    provider offers the required capabilities but all eligible worker hosts are
    temporarily occupied (`CAPACITY_BUSY`, `retryable: true`,
    `retryAfterSeconds`), enter a non-blocking wait (`retryAfterSeconds`) and
    retry rather than overloading the local control host, falling back
    immediately to the local `test` queue only when no external provider is
    present, when an external provider cannot guarantee `exclusive` resource
    isolation, or when `CAPABILITY_UNAVAILABLE` (`retryable: false`) is
    returned (`US-43`, `AR-16`, `AC-27`). (2026-12-06)
    - The user's words (2026-12-06): "Go with this design."
    - Agent's reading: Adopts recommended Option A on Decision 2 of the
      reviewed design specification.
    - Refines: decision 30.
32. [Agent, taken by the user on 2026-12-06] Map `ios` and `ipados` simulator
    workloads to `require: ["xcode", "simctl", "ci-idle"]` with
    `isolation: "exclusive"` (supporting scarcity-aware placement across
    `durable` and `virtual` workers verified by read-only
    `record_ios_probe.py doctor`), and map `macos` desktop workloads to
    pre-authorized `virtual` images (or
    `require: ["virtual", "xcode", "cua-driver", "ci-idle"]`) with
    `isolation: "exclusive"` verified by `record_macos_probe.py doctor`
    (`US-43`, `AR-16`, `AC-27`). (2026-12-06)
    - The user's words (2026-12-06): "Go with this design."
    - Agent's reading: Adopts recommended Option A on Decision 3 of the
      reviewed design specification.
    - Refines: decision 30.
33. [Agent, taken under the standing default] Serve the built-in machine-local
    `test` queue and per-target `merge-<hash>` queues with one zero-daemon
    stdlib script (`core/scripts/work_queue.py`, including read-only
    `host-id`), add symlink-safe source workspace packaging
    (`core/scripts/stage_workspace.py`), add read-only
    `record_ios_probe.py doctor`, and add zero-`ffmpeg`
    `prepare_audit_jobs.py --rebase-only` so extracted remote `run-<N>/` slices
    relocate onto host paths in milliseconds without entering the local `test`
    queue (`AR-14`, `AR-16`, `AC-26`, `AC-27`). (2026-12-06)
    - Refines: decisions 30, 31, and 32.
