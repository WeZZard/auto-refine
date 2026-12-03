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
