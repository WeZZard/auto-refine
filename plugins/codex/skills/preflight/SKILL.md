---
name: preflight
description: >-
  Detect and initialize the test execution environment (external workers, macOS recorder, and permissions) before auto-refine starts recording. Invoked by auto-refine Step 2.
---

# Preflight

Resolve `SKILL_SCRIPTS` to the `scripts/` directory adjacent to this `SKILL.md` file (for example, `SKILL_SCRIPTS="/path/to/auto-refine/skills/auto-refine/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

## Pre-Run External Capability, Exclusivity & Environment Gate (`macos`, `ios`, `ipados`)

Do not assume test execution must run on the local machine; discover external execution capabilities openly from the session's available tools against a **capabilities + whole-host exclusivity** gate (without hardcoding a single provider in Python scripts; full rules in [./references/continuity-probe.md](./references/continuity-probe.md) and [./references/work-queue.md](./references/work-queue.md)):
- **External Capability & `exclusive` Gate (`macos`, `ios`, `ipados`):** Require `["xcode", "simctl", "ci-idle"]` with `isolation: "exclusive"` for `ios`/`ipados` (verified via read-only `record_ios_probe.py doctor`), and a pre-authorized `virtual` image (or `["virtual", "xcode", "cua-driver", "ci-idle"]`) with `isolation: "exclusive"` for `macos`. If no external capability exists, if an external tool cannot guarantee whole-host resource isolation (locking the worker host, excluding `control`, and passing live telemetry/`ci-idle` checks), or on `CAPABILITY_UNAVAILABLE`, execute locally through the built-in `test` queue. On temporary `CAPACITY_BUSY`, wait non-blockingly for `retryAfterSeconds` and retry.
- **macOS Pre-Run Setup Gate (`platform == "macos"` only):** Complete this mandatory gate before auto-refine Step 3 so `ui-capture` subagents remain strictly non-interactive; full procedures and exit-code details live in [./references/macos-vm-setup.md](./references/macos-vm-setup.md) (Section 0):
- **Stage A (`CK-1` — Target Topology):** Inspect `~/.config/auto-refine/macos-env.json` (`record_macos_probe.py env-config --show`); never store personal VM paths or host topology in shared `.auto-refine/config.json`. Respect `declined_vm_recommendation` (`--decline-vm` / `--clear-vm-decline`). Detect local hypervisors or `mcp-relay` (`relay_probe(scope="host")` + `relay_acquisition_capabilities`; never use `relay_search` to assume `AutoRefineMacRecorder.app` is missing), rank and audit cluster images via `rank-images` and `audit-cluster-sync` (leasing synced nodes only), and persist `--mode` (`local`, `isolated-vm`, `physical-mac`), `--provider`, `--target`, and `--os-version` via `env-config` (isolated per target key).
- **Stage B (`CK-2` — Read-Only Doctor & Probe Compatibility):** Run inside the resolved target:
  ```bash
  python3 $SKILL_SCRIPTS/record_macos_probe.py doctor [--check-update] [--check-probe-compat --target-app <path>]
  ```
  `--check-update` / `check-update` is strictly non-blocking. **Exit `0`**: skip Setup with zero writes and go to auto-refine Step 3. **Exit `17`** (`check-probe-compat`): rebuild with `relaxed_debug_signing`, run in `isolated-vm`, or pass `--probe-mode off`. **Local exit `11`/`12`/`13`/`15`**: run targeted Setup (`install-recorder --remove-legacy-applications` on `13`; `request-permission` on `15` unless `system_consent_modal_present`, where the user clicks **Allow**), then re-run `doctor` until exit `0`. **Non-zero in `isolated-vm` / `physical-mac`**: stop before waves and follow `./references/macos-vm-setup.md` (offering `relay_console_open` / `relay_console_resolve` on `isolated-vm` exit `15` **only** when `relay_acquisition_capabilities` confirms interactive VNC console support; otherwise offline VM or physical-Mac instructions). Use `uninstall-recorder [--purge-config] [--dry-run]` to retire a recorder.

> [!IMPORTANT]
> **Avoid macOS Screen Recording Re-Prompts (Suggest, Never Run):** macOS 15+ asks twice before unattended capture and re-prompts after **30 days without a capture** (`doctor` exit `15` catches it). Brief once when baking or configuring a VM/remote Mac, when `CK-1` first sets or switches `macos_execution_mode` / `vm_target`, when `CK-2` Setup runs, or on `doctor` exit `15` (never repeat on unchanged `doctor` exit `0` runs).
> - **Trap 1 (Two-step approval):** System Settings is only step 1; the first capture shows *"AutoRefineMacRecorder is requesting to bypass the system private window picker and directly access your screen and audio"*. Run `doctor`, click **Allow**, and confirm exit `0` before saving any VM image.
> - **Trap 2 (30-day re-prompt):** Idle Macs or VM images saved >30 days ago re-prompt on next capture.
> - **Delivery:** When `doctor != 0` or baking/configuring a VM or host, explain both traps first, show a single-select picker (presenting a concise numbered choice list) (`isolated-vm`: `RO-2`, `RO-3`, `RO-4`, *Skip for now*; `local` / `physical-mac`: `RO-1`, `RO-3`, `RO-4`, *Skip for now*), and paste **only the chosen option's** steps from `./references/macos-vm-setup.md`. When `doctor` exits `0` right after a `CK-1` target switch during a run, emit a brief non-blocking note naming matching `RO-*` options and continue to auto-refine Step 3.
> - **Options:** `RO-1` daily keep-warm LaunchAgent (`local`, `physical-mac`); `RO-2` base-image refresh within 3 weeks (`isolated-vm`); `RO-3` MDM `com.apple.applicationaccess` profile with `forceBypassScreenCaptureAlert = true` (MDM-only, macOS 15.1+); `RO-4` far-future date in replayd `ScreenCaptureApprovals.plist` (`isolated-vm`; any mode).
> - **Rules:** **MUST NOT** run, install, load, write, or upload any `RO` option, click **Allow**, or suggest editing `TCC.db`; do not wait before auto-refine Step 3 when `doctor` exits `0`.
