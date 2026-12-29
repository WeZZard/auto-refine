# Choosing a test host and scheduling work

Keep each destination and platform in a separate session. Before a native capture, find available workers through the host's tools and machine-local settings. Recheck the target inside the worker before running tests.

## Choose where to run

- An external worker must reserve the whole remote host exclusively. Compare `work-queue host-id` on both machines. Require different IDs. Check that no jobs compete for input, display, GPU or simulators, and that CPU, memory, thermal and CI activity permit testing. A VM sharing the controller's CPU counts as local.
- For iOS and iPadOS, require Xcode, `simctl` and a matching Simulator runtime. For macOS, require Xcode, a real-input driver and a pre-authorized recorder in an unlocked desktop session. Run the platform's `doctor` in the target.
- If the provider reports `CAPACITY_BUSY`, wait for `retryAfterSeconds` without polling continuously and retry. If no provider qualifies or it reports `CAPABILITY_UNAVAILABLE`, use the local test queue. Stop if the selected host cannot provide real input and synchronized capture.

## Schedule tests

- Serialize local builds, recordings, frame extraction and regression suites through the machine's `test` queue. Submit full builds and `full_test_command` yourself. Native `record-case` and decoding with `capture slice` queue themselves. Diagnostics and rebasing an existing plan need no queue slot.
- Use `work-queue run` for short tasks. For long tasks save the ID from `work-queue submit` and repeat `work-queue wait` on that ID if a wait expires. Never resubmit a job just because the wait ended.
- Let the queue own each command's lock. Never hold a slot across separate commands. Reserve `AUTO_REFINE_QUEUE=off` for isolated test harnesses or hosts where competing sessions are impossible.
- Run offloaded builds, capture, slicing and regression tests on the exclusive worker. They do not consume the controller's test queue. Release every lease and driver session in a `finally` block.

## Land a verified wave

Select the destination repository and branch with `work-queue run --merge-target` even when tests ran remotely. Worktrees targeting the same branch share that queue. If the branch has moved, merge the target into the session branch in its worktree, repeat the full regression suite and retry the fast-forward through the same merge queue.
