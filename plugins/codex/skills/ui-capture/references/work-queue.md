# Test-Time Queue and Merge Queues (`work_queue.py`)

Several `auto-refine` sessions, in any agent runtime, may run on one machine at
the same time. They share its CPU, so their test-time work runs through one
machine-global queue, and their merges onto a shared branch run through the
merge queue of that branch.

## 1. Queues

- **Test-time queue (`test`).** One per machine, shared by every session in
  every agent runtime. It runs one work item at a time, in submission order.
- **Merge queue (`merge-<hash>`).** One per merge target (repository and
  branch). Worktrees of one repository share their target's merge queue;
  different targets never share one.
- Queues live under `~/Library/Application Support/AutoRefine/queues` on macOS
  (`$AUTO_REFINE_QUEUE_ROOT` overrides it).

## 2. What Goes Through the Test-Time Queue

- `record_ios_probe.py record-case`, `record_macos_probe.py record-case`,
  `extract_frames.py` and `prepare_audit_jobs.py` queue themselves. Call them as
  usual; they wait for their turn and return their own output and exit code.
- `full_test_command` and any other full build or test run: submit it to the
  `test` queue yourself (Section 3).
- Work that runs inside a remote VM guest is not queued on the host.
- Never wrap these commands in your own lock, and never hold anything open
  across commands.

## 3. Submitting and Waiting

```bash
Q="python3 <SCRIPT_PREFIX>/work_queue.py"
$Q submit --label "full tests" -- sh -c '<full_test_command>'   # prints JSON with "id"
$Q wait <id>            # streams output; exits with the command's exit code
$Q status               # the test queue: every item, its state and position
$Q status --all         # every queue on this machine
$Q cancel <id>
```

- `submit` returns at once. `wait` is safe to repeat: if your runtime limits
  how long one tool call may run, use `wait <id> --timeout <sec>` (exit `75`
  means "still queued or running; wait again") or your runtime's waiting tool
  (for example, Monitor in Claude Code) on `wait <id>`.
- `run` is `submit` followed by `wait`, for commands that finish well within
  one tool call.
- Exit codes: the command's own code; `124` time limit reached (default
  3600 s for `test`, 1800 s for merge queues; `--timeout 0` disables);
  `130` cancelled; `69` the runner died; `75` the wait limit expired; `2` usage
  error.
- Inside a running `test` item, `run` into `test` runs the nested command
  inline, and `submit` into `test` exits `2`, so nested work cannot deadlock.

## 4. Landing a Wave Through the Merge Queue

When a session lands a verified wave from its worktree onto a shared branch,
run the landing command through that branch's merge queue:

```bash
$Q run --merge-target <target_repo> <target_branch> -- \
  git -C <target_repo> merge --ff-only <session_branch>
```

If the fast-forward fails because the target moved, merge the target into the
session branch in the worktree, re-run `full_test_command` through the `test`
queue, and submit the landing again.

## 5. Disabling

`AUTO_REFINE_QUEUE=off` makes the skill's scripts run their work directly. Use it
only when no other session can run on the machine.
