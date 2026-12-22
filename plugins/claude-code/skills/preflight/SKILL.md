---
name: preflight
description: >-
  Detect and initialize the test execution environment (external workers, macOS recorder, and permissions) before auto-refine starts recording. Invoked by auto-refine Step 2.
---

# Preflight

Resolve `SKILL_SCRIPTS` via Claude Code's plugin root (`SKILL_SCRIPTS="${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts"`), while keeping `.auto-refine/...` paths relative to the target repository root.

## 0. Source & Target Capture Capability Gate (Fail Closed)

When `<session_dir>/brief.json` exists, verify that both the source artifact (when distinct from the target app, e.g., Playwright + Chromium for HTML prototypes) and the target application platform have a working real-input driver and synchronized screen recorder before building or starting waves (passing `--workspace-dir "$PWD"` when the target project has not been scaffolded yet):

```bash
python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/session_brief.py check-capabilities --session-dir "$session_dir" --workspace-dir "$PWD" --skip-live-doctor
```

- **Exit `12` (unsupported target platform or missing driver/recorder, e.g., Android/Windows or missing Playwright):** Tell the user plainly which capability is missing and **stop the process immediately** (never improvise screenshot-only or accessibility-action fallbacks). Note that `--skip-live-doctor` records `verified: false` (preliminary check only); after resolving any isolated external execution target and completing the platform setup checks below, re-run `check-capabilities` without `--skip-live-doctor` inside the execution target to persist `verified: true` in `brief.json`, then return to the remaining `auto-refine` Step 2 substeps (2.4–2.6) before starting Step 3 waves.

## Pre-Run Execution Environment & Isolation Gate (`macos`, `ios`, `ipados`)

Do not assume test execution must run on the local machine; discover external execution targets openly from the session's available tools against a **single-tenant isolation** gate (full rules in [./references/continuity-probe.md](./references/continuity-probe.md) and [./references/work-queue.md](./references/work-queue.md)):

- **External Single-Tenant Isolation Gate (`macos`, `ios`, `ipados`):** When offloading to an external host or VM, verify it provides the required platform toolchain (Xcode and Simulator for `ios`/`ipados`, verified via read-only `record_ios_probe.py doctor`; Xcode, a real-input driver, and a pre-authorized recorder for `macos`) with dedicated single-tenant host or VM isolation (no competing jobs sharing display, input focus, GPU, or simulators). If no isolated external target is available, execute locally through the built-in `test` queue; if an external target is temporarily busy, wait non-blockingly and retry.
- **macOS Pre-Run Setup Gate (`platform == "macos"` only):** Complete this mandatory gate before auto-refine Step 3 so `ui-capture` subagents remain strictly non-interactive; full procedures and exit-code details live in [./references/macos-vm-setup.md](./references/macos-vm-setup.md) (Section 0):
- **Stage A (`CK-1` — Target Topology):** Inspect `~/.config/auto-refine/macos-env.json` (`record_macos_probe.py env-config --show`); never store personal VM paths or host topology in shared `.auto-refine/config.json`. Respect `declined_vm_recommendation` (`--decline-vm` / `--clear-vm-decline`). Detect available local hypervisors or remote macOS VM/host providers from the session's tools and persist `--mode` (`local`, `isolated-vm`, `physical-mac`), `--provider`, `--target`, and `--os-version` via `env-config` (isolated per target key).
- **Stage B (`CK-2` — Read-Only Doctor & Probe Compatibility):** Run inside the resolved target:

  ```bash
  python3 ${CLAUDE_PLUGIN_ROOT}/skills/auto-refine/scripts/record_macos_probe.py doctor [--check-update] [--check-probe-compat --target-app <path>]
  ```

  `--check-update` / `check-update` is strictly non-blocking. **Exit `0`**: skip Setup with zero writes and go to auto-refine Step 3. **Exit `17`** (`check-probe-compat`): rebuild with `relaxed_debug_signing`, run in `isolated-vm`, or pass `--probe-mode off`. **Local exit `11`/`12`/`13`/`15`**: run targeted Setup (`install-recorder --remove-legacy-applications` on `13`; `request-permission` on `15` unless `system_consent_modal_present`, where the user clicks **Allow**), then re-run `doctor` until exit `0`. **Non-zero in `isolated-vm` / `physical-mac`**: stop before waves and follow `./references/macos-vm-setup.md` (on `isolated-vm` exit `15`, use whatever interactive VM display or console the user's VM provider supports so the user can click **Allow** themselves; otherwise give offline VM or physical-Mac instructions).

> [!IMPORTANT]
> **Avoid macOS Screen Recording Re-Prompts (Suggest, Never Run):** Brief once when baking or configuring a VM/remote Mac, when `CK-1` first sets or switches `macos_execution_mode` / `vm_target`, when `CK-2` Setup runs, or on `doctor` exit `15` (never repeat on unchanged `doctor` exit `0` runs).
>
> - **Trap 1 (Two-step approval):** When briefing, read UX Pitfall 1 in the opening callout of [./references/macos-vm-setup.md](./references/macos-vm-setup.md) and explain it to the user.
> - **Trap 2 (30-day re-prompt):** When briefing, read UX Pitfall 2 in the opening callout of [./references/macos-vm-setup.md](./references/macos-vm-setup.md) and explain it to the user.
> - **Delivery:** When `doctor != 0` or baking/configuring a VM or host, explain both traps first, show a single-select picker (using `AskUserQuestion` when available) (`isolated-vm`: `RO-2`, `RO-3`, `RO-4`, *Skip for now*; `local` / `physical-mac`: `RO-1`, `RO-3`, `RO-4`, *Skip for now*), and paste **only the chosen option's** steps from `./references/macos-vm-setup.md`. When `doctor` exits `0` right after a `CK-1` target switch during a run, emit a brief non-blocking note naming matching `RO-*` options and continue to auto-refine Step 3.
> - **Options:** `RO-1` daily keep-warm LaunchAgent (`local`, `physical-mac`); `RO-2` base-image refresh within 3 weeks (`isolated-vm`); `RO-3` MDM `com.apple.applicationaccess` profile (MDM-only, macOS 15.1+); `RO-4` far-future date (`isolated-vm`; any mode).
> - **Rules:** **MUST NOT** run, install, load, write, or upload any `RO` option, click **Allow**, or suggest editing `TCC.db`; do not wait before auto-refine Step 3 when `doctor` exits `0`.
