# Machine-Local Test-Time Queue and Per-Target Merge Queues (`autorefine.py work-queue`)

Several `auto-refine` sessions, in any agent runtime, may run on one machine at the same time. Local sessions share the host CPU, so local test-time workloads run one at a time through one machine-local `test` queue, and branch landings onto a shared branch run through that branch's isolated merge queue.

## 1. Queues and External Exclusivity Boundary

- **Machine-local test-time queue (`test`).** One per host, shared by every local `auto-refine` session in every agent runtime (including local single-host VMs whose vCPUs consume the host's own CPU). It runs one work item at a time in submission order.
- **External `exclusive` bypass.** When test-time workloads (compilation, synchronized recording, frame extraction, and `full_test_command`) are offloaded to an external worker with verified whole-host `isolation: "exclusive"` isolation (locking the remote worker host, excluding the local control host, and passing live CPU/memory/thermal/`ci-idle` telemetry gates), they run outside the local `test` queue so multiple platforms execute in parallel without blocking each other.
- **Strict local fallback.** Whenever no external provider is available, when an external tool cannot guarantee whole-host resource isolation and exclusivity, or when an external provider returns `CAPABILITY_UNAVAILABLE`, execute locally through the built-in `test` queue.
- **Per-target merge queue (`merge-<hash>`).** One per merge target (repository and branch). Worktrees of one repository share their target's merge queue; different repositories or branches never share a queue.
- Queues live under `~/Library/Application Support/AutoRefine/queues` on macOS (`$AUTO_REFINE_QUEUE_ROOT` overrides it; `${XDG_STATE_HOME:-~/.local/state}/auto-refine/queues` on Linux). Each queue stores state in an ACID SQLite WAL database (`queue.db`), runs through one single-writer worker process gated by a kernel `flock` lease (`worker.lock`) and a local UNIX domain socket control channel, and supervises external commands in an isolated process group watched via an anonymous pipe EOF so worker crashes, timeouts, and cancellations never leave orphaned processes or head-of-line deadlocks.

## 2. What Goes Through the Local Test-Time Queue

- `autorefine.py capture ios record-case`, `autorefine.py capture macos record-case`, and `autorefine.py capture slice` (when decoding frames, not under `--rebase-only`) queue themselves on the machine where they run. Call them as usual; they wait for their turn and return their own output and exit code.
- `full_test_command` and any other full local build or test run: submit it to the `test` queue yourself (Section 3).
- Lightweight read-only inspection and host metadata commands (`autorefine.py work-queue host-id`, `autorefine.py capture ios doctor`, `autorefine.py capture macos doctor`, and `autorefine.py capture slice --rebase-only`) never enter the `test` queue.
- Never wrap these commands in your own lock, and never hold anything open across commands.

## 3. Submitting, Waiting, and Host Identity

```bash
q() { python3 "<SCRIPT_PREFIX>/autorefine.py" work-queue "$@"; }
q host-id                                                      # prints {"host_id", "platform"} without touching queues
q submit --label "full tests" -- sh -c '<full_test_command>'   # prints JSON with "id"
q wait <id>            # streams output; exits with the command's exit code
q status               # the test queue: every item, its state and position
q status --all         # every queue on this machine
q cancel <id>
```

- `submit` returns at once. `wait` is safe to repeat: if your runtime limits how long one tool call may run, use `wait <id> --timeout <sec>` (exit `75` means "still queued or running; wait again") or your runtime's waiting tool (for example, Monitor in Claude Code) on `wait <id>`.
- `run` is `submit` followed by `wait`, for commands that finish well within one tool call.
- Exit codes: the command's own code; `124` time limit reached (default `3600` s for `test`, `1800` s for merge queues; `--timeout 0` disables); `130` cancelled; `69` the runner died (`abandoned`); `75` the wait limit expired; `2` usage error.
- Inside a running item (`AUTO_REFINE_QUEUE_ITEM=<queue>`), `run` into the same queue runs the nested command inline, and `submit` into the same queue exits `2`, preventing nested-wait deadlocks.

## 4. Landing a Wave Through the Merge Queue

When any session (local or externally offloaded) lands a verified wave from its worktree onto a shared branch, run the landing command through that branch's merge queue:

```bash
q run --merge-target <target_repo> <target_branch> -- \
  git -C <target_repo> merge --ff-only <session_branch>
```

If the fast-forward fails because the target branch moved, merge the target into the session branch in the worktree, re-run `full_test_command` (in the external exclusive worker or through the local `test` queue), and submit the landing again.

## 5. Disabling

`AUTO_REFINE_QUEUE=off` makes the skill's scripts run their work directly. Use it only in isolated test harnesses or when no other session can run on the machine.
