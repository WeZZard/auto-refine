---
name: preflight
description: >-
  Detect and initialize the test execution environment (external workers, macOS recorder, and permissions) before auto-refine starts recording. Invoked by auto-refine Step 2.
---

# Preflight

Use the absolute path of the `scripts/` directory beside the `SKILL.md` Pi loaded for `preflight` as `$SKILL_SCRIPTS`. Keep `.auto-refine/` paths relative to the target repository root. If Pi's shell resolves `python3` to an older version, use the Python 3.15 interpreter explicitly.

If Pi has no subagent tool, run each delegated assignment in a fresh `pi --print --no-session` process. Apply the assignment's tool and context restrictions at launch.

Use `python3 "$SKILL_SCRIPTS/autorefine.py" --help` to list available groups. Append `--help` to a group or command such as `capture macos doctor` for arguments, examples and exit codes.

## Check the source and destination

1. When `brief.json` exists, run `session check-capabilities` with `--skip-live-doctor` for the destination and any distinct source. Use the current workspace if the destination project is still pending. Select a driver that can exercise the intended action with real input, including when reusing a UI test. Verify synchronized recording separately for app runs. Never substitute accessibility actions for real input.
2. Apply the [execution host and queue rules](./references/execution-host.md). Confirm the toolchain and isolation inside the selected worker. For iOS and iPadOS, verify the chosen Simulator using `capture ios doctor` with `--platform ios` or `--platform ipados`. For macOS, complete the setup below.
3. Interactive cases for iOS, iPadOS and macOS apps require a continuity probe. Get the app's bundle ID from the selected build or launch configuration and verify that the app can load the probe through the chosen launch method. Visual-only cases can omit the probe. If a required capability is missing, try a compatible build, driver or host within the user's constraints. Stop and explain any remaining gap.
4. A preliminary check leaves `verified` false. Before returning to the caller, repeat `session check-capabilities` without `--skip-live-doctor` on the execution target and require `verified` to be true. The web check verifies browser launch only. For web app runs, also confirm that `ui-capture` can record synchronized video. If the brief changed during the check, resolve the current target and check again.

## Prepare a macOS target

- Read `capture macos env-config` first. Honor a saved VM decline until the user explicitly revisits it. Discover local or remote options, record the selected mode and target on this machine and keep private topology out of the project configuration.
- Run `capture macos doctor` inside the selected unlocked desktop. Check probe compatibility with the app being captured when applicable. If ready, skip setup and proceed to the final capability check. An optional update check never blocks the run.
- On a local recorder or signature failure, install the verified recorder. Remove a legacy duplicate only when diagnosed. For missing consent, use `request-permission` unless a system consent modal is already present. Only the user can click **Allow**. Recheck readiness after each remedy.
- For a failed remote check, stop before recording and follow the [macOS host setup guide](./references/macos-vm-setup.md). For incompatible probes, use a compatible debug build or isolated VM.
- When configuring a host or VM, switching targets, running setup or encountering a consent failure, explain both consent pitfalls from the guide once. Offer only the options for that host and *Skip for now*. Use the host's built-in choice picker when available, otherwise present a short numbered list in chat. Provide only the selected instructions. For a newly selected target that is already ready, give a brief nonblocking note and continue. Never repeat the briefing for an unchanged ready target.
- Never execute, install, write, load or upload a reminder or approval option for the user. Never edit approval databases or click **Allow**.
