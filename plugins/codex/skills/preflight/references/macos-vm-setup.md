# Preparing a macOS test host

Use this guide for a reusable VM image, a physical test Mac or a change of execution target. The preflight skill controls when to ask the user about setup. Only the user can approve system dialogs or apply the optional reminder settings below. Never suggest editing `TCC.db`. Agents must never modify approval stores.

## Two consent pitfalls

- **A second dialog may appear on first capture.** On macOS 15 and later, enabling AutoRefineMacRecorder in System Settings may leave a second confirmation pending until the first live frame check. Ask the user to click **Allow** in the target desktop. Verify readiness again before saving an image.
- **An idle recorder may prompt again after 30 days.** A saved image freezes its last-use timestamp. A clone of an old image can prompt on its first capture, even if other clones ran recently. Discuss the options below once when the target changes or needs setup.

## 1. Prepare the runner account

1. Sign in to the unlocked desktop as the account that will run the tests. On a VM, work on the writable base image. The account's Application Support directory and recording consent are user-specific.
2. Install the signed recorder during setup. For an offline host, stage a verified archive or signed app. Check for a duplicate in `/Applications` if the user sees two settings entries. Use a development signature only for internal builds.
3. Request permission from the target desktop. Have the user enable **AutoRefineMacRecorder** under **System Settings > Privacy & Security > Screen & System Audio Recording**. The physical Mac's local display is the right place to grant consent. On a VM offer an interactive console only if the provider supports one.
4. Run the live `doctor` check on the target. Require the release signature for distribution. Resolve any remaining consent dialog with the user and repeat until the check passes. A settings toggle alone cannot confirm live capture.
5. Before saving a VM, remove temporary runs, private keys, developer certificates and notary profiles. Shut down gracefully to persist consent, then save the base image. Check that clones reach an unlocked runner desktop before scheduling work.

## 2. Select a worker

- Inspect available macOS hosts and VM images for the requested OS version. An application scan limited to `/Applications` can miss a recorder under `~/Library/Application Support/AutoRefine/`. Verify inside the target.
- On a cluster, prefer fully synchronized images and restrict placement to synchronized hosts. Among compatible versions consider capacity and OS updates. For relay providers, check the reported synchronization counts and console support before acquisition.
- Keep the UI input driver and signed recorder together. They supply different parts of the evidence. Run the live check again after switching the mode, provider, target or OS version.

## 3. Discuss recurring consent with the user

For local and physical Macs, offer the daily reminder option. For a VM, offer the base-image refresh instead. Also offer the management profile for eligible managed machines, the remaining user-managed option and **Skip for now**. Give the steps for the selected option only. Never run, install, write or upload any of these options yourself.

| Option | Applicable hosts | What the user manages |
| --- | --- | --- |
| Daily LaunchAgent (RO-1) | Local or physical Mac | Schedule a live check while the desktop is unlocked. |
| Base-image refresh (RO-2) | Isolated VM | Refresh the writable image at least every three weeks. |
| MDM restrictions profile (RO-3) | Enrolled hosts on macOS 15.1 or later | Manage the policy through the organization's MDM service. |
| Far-future approval date (RO-4) | User-managed host or image | Review the local approval setting and its risks. |

#### `RO-1` Keep-Warm launchd Agent (`local`, `physical-mac`)

A daily `doctor` run launches a separate recorder instance through LaunchServices and takes a 1-frame capture, which resets the timer. Pick an hour outside the user's usual run window. The macOS screen recording indicator appears for about a second. If the screen is locked at that moment, `doctor` exits `14` without capturing, so a daily schedule leaves many chances within 30 days. If the timer has already expired, the dialog appears at the scheduled time instead of during an overnight run, so pick an hour when someone is at the Mac. On an unattended `physical-mac`, keep the runner account logged in and unlocked (automatic login, no screen lock); otherwise every daily run exits `14` and never resets the timer.

1. Write `~/Library/LaunchAgents/com.wezzard-design.auto-refine.recorder-keep-warm.plist`. Replace `<PYTHON3>` with the absolute path of your Python 3.15 interpreter such as `/opt/homebrew/bin/python3` (not a pyenv shim or a virtualenv), and `<SCRIPT_PREFIX>` with the absolute path of the installed skill's `scripts/` directory. launchd starts jobs with a minimal `PATH`, so keep the Homebrew directories that hold `ffmpeg` and `ffprobe`:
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
       <string><SCRIPT_PREFIX>/autorefine.py</string>
       <string>capture</string>
       <string>macos</string>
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
4. After a plugin update moves the skill's `scripts/` directory, update `<SCRIPT_PREFIX>` in the plist, then run the undo and load steps again.

#### `RO-2` Base-Image Refresh Before Day 30 (`isolated-vm`)

A saved image cannot keep itself fresh, and clones are discarded after use, so only refreshing the base image helps. An image prepared with `RO-4` does not need this refresh.

1. Keep the base image name stable so saved target settings and clone commands stay valid. Write the save date in the reminder's notes (or the hypervisor's description field) instead.
2. Set a repeating reminder (calendar, or a host `launchd`/`cron` job that only notifies) for every 3 weeks.
3. On each reminder, refresh the image while the timer is still fresh, so no dialog appears:
   - Boot the **writable base image** (not a clone) in GUI mode and log into the runner account.
   - Run the live `capture macos doctor` check. If a consent dialog appears, ask the user to approve it in the VM window, then verify readiness again.
   - Shut down cleanly (Section 1, Step 5), save the image under the same name, and update the save date in the reminder's notes.

#### `RO-3` MDM Restrictions Profile (MDM-Enrolled Macs Only, macOS 15.1+)

Apple's device-management schema marks `forceBypassScreenCaptureAlert` (`com.apple.applicationaccess`, macOS 15.1+) as not allowed in manually installed profiles, so it only takes effect when an MDM server delivers it.

1. Check enrollment on the target Mac: `profiles status -type enrollment`. If it reports no MDM enrollment, use `RO-1`, `RO-2`, or `RO-4` instead.
2. Upload this payload to the MDM server as a Restrictions profile, replacing both `<UUID>` values with fresh output of `uuidgen`:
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
3. One Jamf administrator reported that the key did not take effect when the profile was first deployed after a Mac had already upgraded to macOS 15.2. After deploying, run `doctor` on one Mac and confirm exit `0` before relying on it.

#### `RO-4` Far-Future Approval Date (`isolated-vm`; Usable in Any Mode)

macOS records each capture app's approval date in `~/Library/Group Containers/group.com.apple.replayd/ScreenCaptureApprovals.plist`. Each key is the path of an approved executable and each value is a date. A far-future date stops the 30-day re-prompt for that app.

Run these steps inside the **writable base image**, logged into the runner account in GUI mode:

1. Complete Section 1, Steps 1–4 first, so the recorder already has both approvals and an entry exists in the file.
2. The folder is protected. Grant Full Disk Access to the terminal app you use (**System Settings > Privacy & Security > Full Disk Access**).
3. List the entries and copy the recorder's key exactly as macOS wrote it:
   ```bash
   plist="$HOME/Library/Group Containers/group.com.apple.replayd/ScreenCaptureApprovals.plist"
   defaults read "$plist"
   ```
   The recorder's executable is normally `~/Library/Application Support/AutoRefine/AutoRefineMacRecorder.app/Contents/MacOS/AutoRefineMacRecorder`.
4. Write a far-future date for that key. Repeat for every other capture tool in the image that should not re-prompt (for example `cua-driver`):
   ```bash
   defaults write "$plist" "<RECORDER_KEY>" -date "3024-01-01 00:00:00 +0000"
   defaults read "$plist"   # confirm the new date
   ```
5. Verify recorder readiness on the target desktop before saving the image.
6. Remove the terminal's Full Disk Access if you granted it only for this. Shut down cleanly (Section 1, Step 5) and save the image.

To undo, delete the entry; the next capture asks for approval again:

```bash
defaults delete "$plist" "<RECORDER_KEY>"
```
