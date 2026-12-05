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
>    You rarely encounter this reminder on an actively used personal Mac because routine captures continuously refresh macOS's last-used timestamp. Saving a VM base image or snapshot freezes that timestamp at bake time—so clones booted more than 30 days after baking appear idle for >30 days to macOS and will re-prompt on first capture. The same happens to any recorder left idle for 30 days. See [Avoiding the 30-Day Re-Prompt](#avoiding-the-30-day-re-prompt) for the options (`RO-1` keep-warm agent, `RO-2` base-image refresh, `RO-3` MDM `com.apple.applicationaccess` `forceBypassScreenCaptureAlert` profile, `RO-4` far-future approval date). Agents only suggest these options; the user runs them.

## 0. Pre-Run Gate (`CK-1` & `CK-2`) & Re-Prompt Briefing Protocol

Run this mandatory two-stage gate before Step 3 whenever `platform == "macos"` so `ui-capture` subagents execute strictly non-interactively:

### Stage A (`CK-1` — Resolve Target Topology First)

- Read the user's current instructions and machine-local preferences at `~/.config/auto-refine/macos-env.json` via `python3 <SCRIPT_PREFIX>/record_macos_probe.py env-config --show`. NEVER store personal VM paths or host-local topology inside shared `.auto-refine/config.json`.
- Check `declined_vm_recommendation`: when `true`, do NOT re-prompt or recommend switching to an isolated VM unless the user explicitly asks to revisit VM setup (clearing the preference with `env-config --clear-vm-decline`). If the user declines a VM recommendation during `CK-1`, persist `python3 <SCRIPT_PREFIX>/record_macos_probe.py env-config --decline-vm`.
- Proactively detect available macOS virtualization (local hypervisors such as Tart, UTM, Parallels, VMware, VirtualBuddy, or Lume, as well as `mcp-relay` via read-only `relay_probe(scope="host")` and `relay_acquisition_capabilities`). Do NOT use `relay_search` to assume `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app` is missing because image scanners only catalog `/Applications`.
- When selecting among `mcp-relay` cluster images, pipe candidates through `python3 <SCRIPT_PREFIX>/record_macos_probe.py rank-images --input - [--required-os <ver>]` (preferring `required_os` match, full node sync `synced_nodes == total_nodes` and `synced_ratio`, newest OS version, and highest `acquirable` capacity) and audit replication parity via `python3 <SCRIPT_PREFIX>/record_macos_probe.py audit-cluster-sync --input - [--image <line>] [--format table]`, completing image sync on lagging nodes before opening general scheduling and restricting leases to synced nodes only.
- Persist any confirmed mode (`local`, `isolated-vm`, `physical-mac`), `--provider`, `--target`, and `--os-version` (for example `macos26` or `macos27`) via `env-config --mode ... [--os-version ...]`. `macos-env.json` isolates per-target verification records under `<mode>:<provider_scope>:<provider>:<target>:<os_version>` so migrating from a single-host VM to a cluster (`migration_recheck_required`), switching OS versions, or falling back to `local` preserves independent verification state.

### Stage B (`CK-2` — Target-Scoped Read-Only Doctor & Probe Compatibility)

Execute inside the resolved target environment (local Mac, acquired VM guest, or physical Mac):

```bash
python3 <SCRIPT_PREFIX>/record_macos_probe.py doctor [--check-update] [--check-probe-compat --target-app <path>]
```

- `--check-update` (or `record_macos_probe.py check-update`) is strictly non-blocking: network errors or timeouts return `"checked": false` and NEVER alter `doctor`'s exit code.
- **Exit `0` (`ready`)**: Skip Setup completely with zero file writes or installs and proceed immediately to Step 3.
- **Exit `17` (`probe_compat_failed` from `--check-probe-compat` or `check-probe-compat`)**: Either `xcrun --find clang` is unavailable or the target `.app` enables Hardened Runtime without `com.apple.security.cs.disable-library-validation` or `com.apple.security.get-task-allow`. Either rebuild with `relaxed_debug_signing`, execute inside an `isolated-vm`, or pass `--probe-mode off` for visual-only capture.
- **Exit `11` / `12` / `13` / `15` (`local` mode)**: Run targeted one-time Setup for the specific failure only (`install-recorder` with `--remove-legacy-applications` on exit `13`; `request-permission` on exit `15` when `system_consent_modal_present` is absent), then re-run `doctor`. When exit `15` reports `system_consent_modal_present`, ask the user to click **Allow** and wait for confirmation before re-running `doctor`; do not start Step 3 until `doctor` exits `0`.
- **Non-zero in `isolated-vm` or `physical-mac`**: Stop before waves and follow Sections 1–3 below. For `isolated-vm` exit `15` consent modals, offer interactive VNC console assistance (`relay_console_open` / `relay_console_resolve`) **ONLY** when `relay_acquisition_capabilities` confirms interactive VNC console support on a VM guest (where the user clicks **Allow**); otherwise fall back to standard offline VM or physical-display instructions.
- **Clean uninstall**: When retiring a host or VM recorder setup, run `python3 <SCRIPT_PREFIX>/record_macos_probe.py uninstall-recorder [--purge-config] [--dry-run]` to stop running `AutoRefineMacRecorder` processes and remove the `.app` bundle, `~/.cache/auto-refine`, and optionally `macos-env.json`.

### Re-Prompt Briefing Trigger & Delivery Rules

- **When to brief (trigger once per event, never repeat on subsequent `doctor` exit `0` runs against the same unchanged target):**
  1. The user asks to prepare, bake, or configure a macOS VM image (`isolated-vm`) or remote test Mac (`physical-mac`).
  2. Stage A (`CK-1`) persists a mode for the first time or changes `macos_execution_mode` or `vm_target` (such as migrating from `local` to `isolated-vm`, or switching to a newly created VM base image).
  3. One-time Setup runs in Stage B (`CK-2`).
  4. `doctor` exits `15` (including `system_consent_modal_present`) in any mode.
- **Interactive Setup / VM Image Baking (`doctor != 0`, or preparing/configuring a VM image or host):** Explain UX Pitfall 1 (two-step approval) and UX Pitfall 2 (30-day re-prompt) in visible text first, then present a single-select picker listing the mode-matching options (`RO-2`, `RO-3`, `RO-4`, plus *Skip for now* for `isolated-vm`; `RO-1`, `RO-3`, `RO-4`, plus *Skip for now* for `local` / `physical-mac`). After the user selects an option, copy **only that selected option's** ready-to-run steps from [Avoiding the 30-Day Re-Prompt](#avoiding-the-30-day-re-prompt) into your message.
- **Already-Ready Target Switch (`doctor` exits `0` right after `CK-1` sets or switches `mode` / `vm_target` during a playtest run):** Do **not** block Step 3 with a picker; emit a short non-blocking note naming the mode-matching `RO-*` options (referencing this guide and offering steps on request) and proceed immediately into Step 3.
- **Hard prohibitions:** Agents **MUST NOT** execute, install, load, write, or upload anything for an `RO` option, **MUST NOT** click **Allow** on the user's behalf, **MUST NOT** suggest editing `TCC.db`, and **MUST NOT** wait for the user's choice before Step 3 when `doctor` exits `0`.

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

### Avoiding the 30-Day Re-Prompt

Apple's macOS 15.1 beta 6 release notes say: "Users will see fewer dialogs
if they regularly use apps in which they have already acknowledged and
accepted the risks." Each option below keeps the timer fresh or turns the
dialog off. `doctor` exit `15` catches any re-prompt an option did not stop. Agents
present the options that match the user's mode and copy the steps into their
message. **Agents MUST NOT run, install, write, or upload any of them.** The
user chooses and runs them.

| Option | Modes | What the user does | Undo |
| --- | --- | --- | --- |
| `RO-1` Keep-warm launchd agent | `local`, `physical-mac` | Installs a per-user LaunchAgent that runs `doctor` once a day. | Unload it and delete the plist. |
| `RO-2` Base-image refresh | `isolated-vm` | Boots the writable base image, runs `doctor`, and re-saves it at least every 3 weeks. | Stop refreshing. |
| `RO-3` MDM Restrictions profile | MDM-enrolled Macs or VMs, macOS 15.1+ | Uploads a profile with `forceBypassScreenCaptureAlert = true` to their own MDM server. | Remove the profile in the MDM server. |
| `RO-4` Far-future approval date | `isolated-vm`; usable in any mode | Writes a far-future date for the recorder into replayd's `ScreenCaptureApprovals.plist` in the base image. | Delete the entry. |

#### `RO-1` Keep-Warm launchd Agent (`local`, `physical-mac`)

A daily `doctor` run launches a separate recorder instance through
LaunchServices and takes a 1-frame capture, which resets the timer. Pick an
hour outside the user's usual run window. The
macOS screen recording indicator appears for about a second. If the screen
is locked at that moment, `doctor` exits `14` without capturing, so a daily
schedule leaves many chances within 30 days. If the timer has already expired,
the dialog appears at the scheduled time instead of during an overnight run, so
pick an hour when someone is at the Mac. On an unattended `physical-mac`, keep
the runner account logged in and unlocked (automatic login, no screen lock);
otherwise every daily run exits `14` and never resets the timer.

1. Write `~/Library/LaunchAgents/com.wezzard-design.auto-refine.recorder-keep-warm.plist`.
   Replace `<PYTHON3>` with the absolute path of a stable interpreter such as
   `/usr/bin/python3` or `/opt/homebrew/bin/python3` (not a pyenv shim or a
   virtualenv), and
   `<SCRIPT_PREFIX>` with the absolute path of the installed skill's
   `scripts/` directory. launchd starts jobs with a minimal `PATH`, so keep
   the Homebrew directories that hold `ffmpeg` and `ffprobe`:
   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>Label</key>
     <string>com.wezzard-design.auto-refine.recorder-keep-warm</string>
     <key>ProgramArguments</key>
     <array>
       <string><PYTHON3></string>
       <string><SCRIPT_PREFIX>/record_macos_probe.py</string>
       <string>doctor</string>
     </array>
     <key>EnvironmentVariables</key>
     <dict>
       <key>PATH</key>
       <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
     </dict>
     <key>StartCalendarInterval</key>
     <dict>
       <key>Hour</key>
       <integer>13</integer>
       <key>Minute</key>
       <integer>0</integer>
     </dict>
     <key>StandardOutPath</key>
     <string>/tmp/auto-refine-recorder-keep-warm.log</string>
     <key>StandardErrorPath</key>
     <string>/tmp/auto-refine-recorder-keep-warm.log</string>
   </dict>
   </plist>
   ```
2. Load it into the logged-in GUI session and run it once to check it:
   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.wezzard-design.auto-refine.recorder-keep-warm.plist
   : > /tmp/auto-refine-recorder-keep-warm.log   # start from an empty log
   launchctl kickstart gui/$(id -u)/com.wezzard-design.auto-refine.recorder-keep-warm
   sleep 15   # doctor runs asynchronously; wait for it to finish
   cat /tmp/auto-refine-recorder-keep-warm.log   # expect "status": "ready"
   ```
3. To undo:
   ```bash
   launchctl bootout gui/$(id -u)/com.wezzard-design.auto-refine.recorder-keep-warm
   rm ~/Library/LaunchAgents/com.wezzard-design.auto-refine.recorder-keep-warm.plist
   ```
4. After a plugin update moves the skill's `scripts/` directory, update
   `<SCRIPT_PREFIX>` in the plist, then run the undo and load steps again.

#### `RO-2` Base-Image Refresh Before Day 30 (`isolated-vm`)

A saved image cannot keep itself fresh, and clones are discarded after use, so
only refreshing the base image helps. An image prepared with `RO-4` does not
need this refresh.

1. Keep the base image name stable so `env-config --target` and clone
   commands stay valid. Write the save date in the reminder's notes (or the
   hypervisor's description field) instead.
2. Set a repeating reminder (calendar, or a host `launchd`/`cron` job that
   only notifies) for every 3 weeks.
3. On each reminder, refresh the image while the timer is still fresh, so no
   dialog appears:
   - Boot the **writable base image** (not a clone) in GUI mode and log into
     the runner account.
   - Run `python3 <SCRIPT_PREFIX>/record_macos_probe.py doctor` and confirm
     exit `0`. If it exits `15`, click **Allow** in the VM window and run
     `doctor` again until it exits `0`.
   - Shut down cleanly (Section 1, Step 5), save the image under the same
     name, and update the save date in the reminder's notes.

#### `RO-3` MDM Restrictions Profile (MDM-Enrolled Macs Only, macOS 15.1+)

Apple's device-management schema marks `forceBypassScreenCaptureAlert`
(`com.apple.applicationaccess`, macOS 15.1+) as not allowed in manually
installed profiles, so it only takes effect when an MDM server delivers it.

1. Check enrollment on the target Mac: `profiles status -type enrollment`.
   If it reports no MDM enrollment, use `RO-1`, `RO-2`, or `RO-4` instead.
2. Upload this payload to the MDM server as a Restrictions profile, replacing
   both `<UUID>` values with fresh output of `uuidgen`:
   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>PayloadType</key>
     <string>Configuration</string>
     <key>PayloadVersion</key>
     <integer>1</integer>
     <key>PayloadIdentifier</key>
     <string>com.wezzard-design.auto-refine.screen-capture-alert</string>
     <key>PayloadUUID</key>
     <string><UUID></string>
     <key>PayloadDisplayName</key>
     <string>Auto Refine Screen Capture Alert Bypass</string>
     <key>PayloadContent</key>
     <array>
       <dict>
         <key>PayloadType</key>
         <string>com.apple.applicationaccess</string>
         <key>PayloadVersion</key>
         <integer>1</integer>
         <key>PayloadIdentifier</key>
         <string>com.wezzard-design.auto-refine.screen-capture-alert.restrictions</string>
         <key>PayloadUUID</key>
         <string><UUID></string>
         <key>forceBypassScreenCaptureAlert</key>
         <true/>
       </dict>
     </array>
   </dict>
   </plist>
   ```
3. One Jamf administrator reported that the key did not take effect when the
   profile was first deployed after a Mac had already upgraded to macOS 15.2.
   After deploying, run `doctor` on one Mac and confirm exit `0` before
   relying on it.

#### `RO-4` Far-Future Approval Date (`isolated-vm`; Usable in Any Mode)

macOS records each capture app's approval date in
`~/Library/Group Containers/group.com.apple.replayd/ScreenCaptureApprovals.plist`.
Each key is the path of an approved executable and each value is a date. A
far-future date stops the 30-day re-prompt for that app.

Run these steps inside the **writable base image**, logged into the runner
account in GUI mode:

1. Complete Section 1, Steps 1–4 first, so the recorder already has both
   approvals and an entry exists in the file.
2. The folder is protected. Grant Full Disk Access to the terminal app you
   use (**System Settings > Privacy & Security > Full Disk Access**).
3. List the entries and copy the recorder's key exactly as macOS wrote it:
   ```bash
   plist="$HOME/Library/Group Containers/group.com.apple.replayd/ScreenCaptureApprovals.plist"
   defaults read "$plist"
   ```
   The recorder's executable is normally
   `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app/Contents/MacOS/AutoRefineMacRecorder`.
4. Write a far-future date for that key. Repeat for every other capture tool
   in the image that should not re-prompt (for example `cua-driver`):
   ```bash
   defaults write "$plist" "<RECORDER_KEY>" -date "3024-01-01 00:00:00 +0000"
   defaults read "$plist"   # confirm the new date
   ```
5. Run `python3 <SCRIPT_PREFIX>/record_macos_probe.py doctor` and confirm exit
   `0`. If the dialog still appears, log out and back in, then run `doctor`
   again.
6. Remove the terminal's Full Disk Access if you granted it only for this.
   Shut down cleanly (Section 1, Step 5) and save the image.

To undo, delete the entry; the next capture asks for approval again:

```bash
defaults delete "$plist" "<RECORDER_KEY>"
```

## 2. Automated / Coordinated Image Environments

- `auto-refine` scripts and skills **MUST NOT** modify `TCC.db` or `replayd`
  approval stores, and **MUST NOT** run the `RO` options themselves; every target image or host is verified strictly through
  `record_macos_probe.py doctor` in an unlocked GUI session with zero-credential
  hygiene checks passing before promotion.
- On MDM-managed macOS 15.1+ fleets, suggest `RO-3` (an MDM Restrictions
  profile with `forceBypassScreenCaptureAlert = true`) to suppress recurring
  system capture confirmation dialogs across clones.
- In orchestrated VM fleets (`mcp-relay`), `cua-driver` (accessibility/GUI input
  and optional screenshot gate) and `AutoRefineMacRecorder.app` (60 fps
  `CLOCK_UPTIME_RAW` recording in `~/Library/Application Support/AutoRefine/`)
  serve complementary roles and coexist in the same image.
- **Cluster Image Ranking (`rank-images`) & Multi-Node Sync Audit (`audit-cluster-sync`):**
  When selecting among `mcp-relay` cluster images, pipe `relay_probe` output into:
  ```bash
  python3 <SCRIPT_PREFIX>/record_macos_probe.py rank-images --input - [--required-os <ver>]
  python3 <SCRIPT_PREFIX>/record_macos_probe.py audit-cluster-sync --input - [--image <line>] [--stale-hours 24] [--format table]
  ```
  Candidates are ordered by `required_os` match first, then full node sync
  (`synced_nodes == total_nodes` and `synced_ratio`), then newest OS version,
  and finally highest `acquirable` capacity. `audit-cluster-sync` identifies
  `lagging`, `missing`, and `unreachable` nodes, flags stale lag exceeding
  `--stale-hours`, and lists `eligible_lease_instances` containing synced hosts
  only so lagging nodes are warmed up or synced before general scheduling.
- **Interactive VNC Console Assistance (`isolated-vm` only):** When `doctor`
  exits `15` (`system_consent_modal_present`) on a VM guest, offer interactive
  VNC console assistance (`relay_console_open` / `relay_console_resolve` /
  `relay_console_cancel`) **ONLY** when `relay_acquisition_capabilities`
  confirms interactive VNC console support for that VM (so the user clicks
  **Allow** themselves; agents **MUST NOT** click **Allow** on the user's
  behalf). Otherwise—such as local hypervisors without relay VNC console,
  offline/air-gapped VMs, or `physical-mac` hosts—fall back to standard
  offline VM GUI or local-display instructions.

## 3. Standalone Remote Physical Test Macs (`physical-mac`)

- Physical test Macs do not use VM snapshot restore or VM VNC console workflows.
- Sign into the physical Mac's test runner desktop account directly (GUI
  console unlocked), run `record_macos_probe.py install-recorder`, run
  `record_macos_probe.py request-permission` on its local display, and verify
  `record_macos_probe.py doctor` exits `0` before dispatching test runs.

## 4. Machine-Local Topology, Probe Compatibility, Updates & Clean Uninstall

- **Per-OS-Version & Cluster Migration Target Isolation (`env-config`):**
  Machine-local preferences in `~/.config/auto-refine/macos-env.json` store
  independent `"targets"` entries classified by `provider_scope` (`single-host-vm`
  vs. `cluster`) and keyed by `<mode>:<provider_scope>:<provider>:<target>:<os_version>`:
  ```bash
  python3 <SCRIPT_PREFIX>/record_macos_probe.py env-config \
    --mode isolated-vm --provider tart --target pilot-macos27-work --os-version macos27
  ```
  Migrating from a single-host VM to a cluster clears inherited verification
  (`migration_recheck_required=true`, `last_doctor_status=null`), and switching
  between `macos26`, `macos27`, or falling back to `local` keeps each
  target's `environment_fingerprint`, `os_version`, `last_doctor_status`, and
  `updated_at_utc` isolated. Users who prefer to stay on `local` without
  repeated VM prompts can persist `"declined_vm_recommendation": true` via
  `env-config --decline-vm` (and clear it later with `env-config --clear-vm-decline`).
- **Probe Injection Compatibility (`check-probe-compat`):** Before attaching
  `AutoRefineMacContinuityProbe.dylib`, check compiler availability (`xcrun --find clang`),
  SIP (`csrutil status`), and target `.app` Hardened Runtime entitlements:
  ```bash
  python3 <SCRIPT_PREFIX>/record_macos_probe.py check-probe-compat --target-app /path/to/Target.app
  python3 <SCRIPT_PREFIX>/record_macos_probe.py doctor --check-probe-compat --target-app /path/to/Target.app
  ```
  If Hardened Runtime (`flags=...runtime`) is enabled without
  `com.apple.security.cs.disable-library-validation` or
  `com.apple.security.get-task-allow` (or `clang` is missing), `check-probe-compat`
  and `doctor --check-probe-compat` exit `17` (`EXIT_PROBE_COMPAT`) and recommend
  `relaxed_debug_signing`, testing in an `isolated_vm`, or passing
  `--probe-mode off` to `record-case`.
- **Non-Blocking Update Check (`check-update`):** Run
  `record_macos_probe.py check-update` or pass `--check-update` to `doctor`.
  Network errors or timeouts (`--timeout-sec 3.0`) return `"checked": false`
  and never alter `doctor` exit codes or block a run.
- **Clean Uninstall (`uninstall-recorder`):** Stop any running
  `AutoRefineMacRecorder` processes (`pkill -x AutoRefineMacRecorder`) and remove
  the `.app` bundle, empty `AutoRefine/` parent directory, and probe cache
  (`~/.cache/auto-refine`):
  ```bash
  python3 <SCRIPT_PREFIX>/record_macos_probe.py uninstall-recorder [--purge-config] [--dry-run]
  ```
  Pass `--dry-run` to preview removals without modifying disk or processes, and
  `--purge-config` to also delete `~/.config/auto-refine/macos-env.json`.
