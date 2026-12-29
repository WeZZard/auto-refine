# Choosing a host and scheduling work

A **host** is the machine or virtual machine (VM) where builds, tests and captures run. It can be local or remote. The **controller** is the machine coordinating the session. A VM sharing the controller's CPU counts as local.

## Choose where to run

Keep each destination and platform in a separate session. Before capture, use the controller's tools and machine-local settings to find hosts that can run the source or destination and capture the intended interaction.

- For remote work, reserve the entire host exclusively. Compare `work-queue host-id` on the controller and remote host and require different IDs. Check that no jobs compete for input, display, GPU or simulators, and that CPU, memory, thermal and CI activity permit testing.
- If the provider reports `CAPACITY_BUSY`, wait for `retryAfterSeconds` without polling continuously and retry. If no provider qualifies or it reports `CAPABILITY_UNAVAILABLE`, use the local test queue.

## Verify the selected host

Before testing, check the target on the selected host. Require real input for every interaction and synchronized video for app runs. Stop if the host cannot meet the capture requirements.

- For web apps and HTML prototypes, verify that the browser launches and the driver can perform the intended interaction.
- For iOS and iPadOS apps, require Xcode, `simctl` and a matching Simulator runtime. Run `capture ios doctor` for the chosen Simulator with `--platform ios` or `--platform ipados`.
- For macOS apps, require Xcode, a real-input driver and a pre-authorized recorder. Run `capture macos doctor` in the unlocked desktop session.

## Schedule tests

- Serialize local builds, recordings, frame extraction and regression suites through the machine's `test` queue. Submit full builds and `full_test_command` yourself. `capture ios record-case`, `capture macos record-case` and decoding with `capture slice` queue themselves. Diagnostics and rebasing an existing plan need no queue slot.
- Use `work-queue run` for short tasks. For long tasks save the ID from `work-queue submit` and repeat `work-queue wait` on that ID if a wait expires. Never resubmit a job just because the wait ended.
- Let the queue own each command's lock. Never hold a slot across separate commands. Reserve `AUTO_REFINE_QUEUE=off` for isolated test harnesses or hosts where competing sessions are impossible.
- Run offloaded builds, capture, slicing and regression tests on the reserved remote host. They do not consume the controller's test queue. Release every lease and driver session in a `finally` block.

## Land a verified wave

Select the destination repository and branch with `work-queue run --merge-target` even when tests ran remotely. Worktrees targeting the same branch share that queue. If the branch has moved, merge the target into the session branch in its worktree, repeat the full regression suite and retry the fast-forward through the same merge queue.
