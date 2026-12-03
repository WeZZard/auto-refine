# macOS VM & Test Host Screen Recording Setup Guide

This guide describes how to pre-authorize and verify `AutoRefineMacRecorder.app`
(`~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app`) across
any macOS virtualization tool (Tart, UTM, Parallels Desktop, VMware Fusion,
VirtualBuddy, Lume, cloud macOS instances, or optional `mcp-relay` guests) as
well as standalone remote physical test Macs.

> [!IMPORTANT]
> **Two macOS Virtualization UX Traps to Watch For:**
>
> 1. **UX Pitfall 1 — System Settings Toggle Alone Leaves a Hidden Second Popup:**
>    Enabling `AutoRefineMacRecorder` in **System Settings > Privacy & Security > Screen & System Audio Recording** only completes step 1 of 2. On macOS 15+, macOS does not display its second confirmation dialog (*"AutoRefineMacRecorder is requesting to bypass the system private window picker and directly access your screen and audio"*) until an actual screen capture runs (`doctor`). Sealing or snapshotting a VM right after toggling System Settings leaves clones blocked by that popup on first capture.
> 2. **UX Pitfall 2 — Frozen VM Timestamp Triggers a 30-Day Re-Prompt (Unlike Daily-Use Macs):**
>    You rarely encounter this reminder on an actively used personal Mac because routine captures continuously refresh macOS's last-used timestamp. Saving a VM base image or snapshot freezes that timestamp at bake time—so clones booted more than 30 days after baking appear idle for >30 days to macOS and will re-prompt on first capture unless the writable base image is booted in GUI to click **Allow** and re-saved, or the VM fleet is governed by an MDM `com.apple.applicationaccess` `forceBypassScreenCaptureAlert` restriction profile.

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
3. **Complete both macOS Screen Recording approvals:**
   - **Approval A — System Settings Screen Recording toggle:** Run:
     ```bash
     python3 <SCRIPT_PREFIX>/record_macos_probe.py request-permission
     ```
     This invokes `CGRequestScreenCaptureAccess()` from the `.app` bundle and
     opens **System Settings > Privacy & Security > Screen & System Audio Recording**
     so you do not have to browse hidden `~/Library/` folders in Finder.
     Toggle **AutoRefineMacRecorder** on. If permission was previously denied or
     expired, reset TCC first (`tccutil reset ScreenCapture com.wezzard-design.auto-refine.mac.recorder`)
     and re-run `request-permission`.
   - **Approval B — System Private-Window-Picker Bypass Confirmation:** On macOS
     15+, enabling the System Settings toggle alone is not enough for
     unattended full-display `ScreenCaptureKit` capture. Run `doctor` (Step 4):
     macOS displays a system confirmation alert (*"AutoRefineMacRecorder is
     requesting to bypass the system private window picker and directly access
     your screen and audio"*), and `doctor` detects that blocking modal and
     exits `15`. Click **Allow** in the VM GUI window.

     > [!WARNING]
     > Do not shut down or snapshot the VM right after toggling System Settings — always complete Step 4 (`doctor` -> click **Allow** -> `doctor` exits `0`) first.
4. **Verify readiness and perform a clean 1-frame capture check before sealing:**
   - Re-run the strictly read-only diagnostic check:
     ```bash
     python3 <SCRIPT_PREFIX>/record_macos_probe.py doctor --require-release-signature
     ```
     Confirm exit code `0` (`status == "ready"`), confirming unlocked GUI session,
     valid non-`cdhash` signature, no quarantine attribute, `ffmpeg`/`ffprobe`,
     no blocking system consent modals (`UserNotificationCenter`,
     `CoreServicesUIAgent`, `SecurityAgent`, `Setup Assistant`) on screen, and a
     live 1-frame `ScreenCaptureKit` smoke capture.
   - Remove any temporary test runs (`.auto-refine/runs/`), private keys,
     developer certificates, or notary profiles before shutting down.
5. **Cleanly shut down and save the base image / snapshot:**
   - Always shut down gracefully (`sudo shutdown -h now` or Apple menu > Shut
     Down) so `tccd` and `replayd` state flush cleanly to disk.
   - Never hard-power-off before saving the template or snapshot. Rebuilding and
     overwriting `AutoRefineMacRecorder.app` later with the same Apple Developer
     certificate and `CFBundleIdentifier` keeps this permission valid without
     re-prompting.

### 30-Day Inactivity Re-Prompt Behavior on Frozen VM Base Images

- After you click **Allow** on the system private-window-picker dialog, macOS
  (`replayd`) tracks when `AutoRefineMacRecorder` was last used and
  re-displays the confirmation alert if the app goes unused for more than
  **30 days** (`2592000` seconds).
- On an actively used host Mac, routine captures keep advancing that timestamp.
  On a frozen VM base image or snapshot, however, the timestamp saved inside the
  image does not advance while the image sits idle—so new clones booted more than
  30 days after the base image was saved will show that dialog again on their
  first capture (which `doctor` catches with exit `15` and `system_consent_modal_present`).
- **Supported ways to handle this behavior:**
  - **Refresh the writable base image periodically:** Boot the writable base
    image in GUI mode, run `record_macos_probe.py doctor`, click **Allow** if
    macOS prompts, confirm exit `0`, and cleanly shut down to save an updated
    base image.
  - **Enterprise / Lab MDM Fleet Suppression (macOS 15.1+):** For MDM-enrolled
    VM fleets, configure Apple's official Restrictions payload
    (`com.apple.applicationaccess`) with `forceBypassScreenCaptureAlert` set to
    `true` via your MDM server. (Self-installed local configuration profiles do
    not activate this key on unmanaged machines.)

## 2. Automated / Coordinated Image Environments

- `auto-refine` scripts and skills **MUST NOT** modify `TCC.db` or `replayd`
  approval stores; every target image or host is verified strictly through
  `record_macos_probe.py doctor` in an unlocked GUI session with zero-credential
  hygiene checks passing before promotion.
- On MDM-managed macOS 15.1+ fleets, use an MDM Restrictions profile
  (`com.apple.applicationaccess` with `forceBypassScreenCaptureAlert = true`) to
  suppress recurring system capture confirmation dialogs across clones.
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
