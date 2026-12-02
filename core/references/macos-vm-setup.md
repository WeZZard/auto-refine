# macOS VM & Test Host Screen Recording Setup Guide

This guide describes how to pre-authorize and verify `AutoRefineMacRecorder.app`
(`~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app`) across
any macOS virtualization tool (Tart, UTM, Parallels Desktop, VMware Fusion,
VirtualBuddy, Lume, cloud macOS instances, or optional `mcp-relay` guests) as
well as standalone remote physical test Macs.

## 1. Universal 5-Step VM Image Baking Workflow (GUI Session)

Follow these five steps whenever preparing or upgrading a reusable macOS VM
base image (`isolated-vm`):

1. **Boot the writable base image with GUI and log into the exact runner account:**
   - Start your VM in GUI mode and sign into the **same macOS desktop user
     account** that automated test runs will execute under (`~/Library/Application Support/`
     and Screen Recording permissions are scoped per user).
   - Enable **Automatic Login** for that desktop account in **System Settings >
     Users & Groups** so cloned VMs boot directly into an active, unlocked
     Aqua WindowServer desktop session.
2. **Install and verify `AutoRefineMacRecorder.app` inside the VM:**
   - Run online installation (verifies `SHA-256`, `codesign`, `stapler`, and `spctl`,
     and strips `com.apple.quarantine` unconditionally):
     ```bash
     python3 <SCRIPT_PREFIX>/record_macos_probe.py install-recorder
     ```
   - For air-gapped VMs or local developer builds, install from a staged archive
     or `.app` bundle (pass `--allow-dev-signed` only for internal Apple
     Development builds):
     ```bash
     python3 <SCRIPT_PREFIX>/record_macos_probe.py install-recorder --from-archive /path/to/AutoRefineMacRecorder-macos-arm64.zip --sha256 <hex>
     ```
   - If an older copy exists at `/Applications/AutoRefineMacRecorder.app`, pass
     `--remove-legacy-applications` (or remove it manually) so System Settings
     does not show duplicate toggles.
3. **Register and manually grant Screen Recording permission:**
   - Run:
     ```bash
     python3 <SCRIPT_PREFIX>/record_macos_probe.py request-permission
     ```
     This invokes `CGRequestScreenCaptureAccess()` from the `.app` bundle and
     opens **System Settings > Privacy & Security > Screen & System Audio Recording**
     so you do not have to browse hidden `~/Library/` folders in Finder.
   - Toggle **AutoRefineMacRecorder** on. If permission was previously denied or
     expired, reset TCC first (`tccutil reset ScreenCapture com.wezzard-design.auto-refine.mac.recorder`)
     and re-run `request-permission`.
4. **Verify readiness and perform a clean 1-frame capture check before sealing:**
   - Run the strictly read-only diagnostic check:
     ```bash
     python3 <SCRIPT_PREFIX>/record_macos_probe.py doctor --require-release-signature
     ```
     Confirm exit code `0` (`status == "ready"`), confirming unlocked GUI session,
     valid non-`cdhash` signature, no quarantine attribute, `ffmpeg`/`ffprobe`,
     and a live 1-frame `ScreenCaptureKit` smoke capture (which also clears any
     first-time / 30-day consent dialog).
   - Remove any temporary test runs (`.auto-refine/runs/`), private keys,
     developer certificates, or notary profiles before shutting down.
5. **Cleanly shut down and save the base image / snapshot:**
   - Always shut down gracefully (`sudo shutdown -h now` or Apple menu > Shut
     Down) so `tccd` and `ScreenCaptureApprovals` state flush cleanly to disk.
   - Never hard-power-off before saving the template or snapshot. Rebuilding and
     overwriting `AutoRefineMacRecorder.app` later with the same Apple Developer
     certificate and `CFBundleIdentifier` keeps this permission valid without
     re-prompting.

## 2. Automated / Headless Image Pipelines (SIP-Disabled Policy)

- On **SIP-enabled** VMs and physical Macs, automated scripts **MUST NOT** modify
  `TCC.db` or `ScreenCaptureApprovals.plist`; use the GUI workflow in Section 1.
- Only in **SIP-disabled**, offline automated base-image pipelines (such as
  headless image builders) may controlled image provisioning pre-populate
  permission state, and any such image **MUST** still boot to an unlocked GUI
  session and pass `record_macos_probe.py doctor` (including the live 1-frame
  smoke capture) plus a zero-credential hygiene check before promotion.
- In orchestrated VM fleets (`mcp-relay`), `cua-driver` (accessibility/GUI input
  and optional screenshot gate) and `AutoRefineMacRecorder.app` (60 fps
  `CLOCK_UPTIME_RAW` recording in `~/Library/Application Support/AutoRefine/`)
  serve complementary roles and coexist in the same image.

## 3. Standalone Remote Physical Test Macs (`physical-mac`)

- Physical test Macs do not use VM snapshot restore or VM VNC console workflows.
- Sign into the physical Mac's test runner desktop account directly (GUI
  console unlocked), run `record_macos_probe.py install-recorder`, run
  `record_macos_probe.py request-permission` on its local display, and verify
  `record_macos_probe.py doctor` exits `0` before dispatching test runs.
