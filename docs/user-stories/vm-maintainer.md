# User Stories: VM Maintainer

## US-15: Single-VM-to-Cluster Migration Isolation and Multi-Node Sync Verification

- **Profile:** VM & Environment Maintainer (`UP-2`).
- **Intent:** When moving macOS visual testing from a single-host local VM (`single-host-vm` provider scope) to an orchestrated multi-host cluster (`cluster` provider scope), prior readiness state from the standalone VM must never carry over, and multi-node image revision drift must be surfaced clearly before opening cluster scheduling.
- **Contracts:**
  - `record_macos_probe.py save_local_env_config()` classifies each `isolated-vm` configuration into `provider_scope` (`"cluster"` for cluster/relay providers vs. `"single-host-vm"` for standalone local hypervisors), includes `provider_scope` inside `_build_target_key()`, resets `last_doctor_status = None`, and sets `migration_recheck_required = True` whenever switching scopes onto an unverified target.
  - `record_macos_probe.py audit-cluster-sync` inspects cluster node inventories and raises an explicit warning whenever any worker node lags behind the latest image generation or revision, lags on age threshold, or is missing/unreachable.

## US-16: Multi-Node Image Sync Monitoring, Staleness Alerts, and Synced-Host Lease Filtering

- **Profile:** VM & Environment Maintainer (`UP-2`).
- **Intent:** After promoting an updated base image, track replication across worker hosts, alert on hosts that lag past `stale_hours`, and restrict cluster lease allocation strictly to nodes whose synced copy matches the latest promoted image.
- **Contracts:**
  - `audit_cluster_sync()` reports per-node `sync_status` (`synced`, `lagging`, `missing`, `unreachable`), per-node `lag_age_hours`, boolean `stale`, explicit `alerts`, and `eligible_lease_instances` containing only `synced` nodes.
  - `format_cluster_sync_table()` renders a human-readable ASCII overview of node generation/revision/status/staleness alongside eligible lease hosts and alerts.

## US-39: Compact, Lossless Cross-Platform `SKILL.md` Bundles with Strict 24 KB Enforcement

- **Profile:** VM & Environment Maintainer (`UP-2`).
- **Intent:** Generated `SKILL.md` prompts across Antigravity, Claude Code, and OpenAI Codex must stay compact enough to load without truncation and pass every platform's strict validator while preserving every operational rule, exit code, and safety guardrail.
- **Contracts:**
  - Detailed macOS pre-run runbooks, relay extraction hygiene rules, and defect evidence writing rules live in `core/references/` (`macos-vm-setup.md`, `continuity-probe.md`, `comparison-report.md`) and are linked directly from `core/prompts/auto-refine.skill.md`.
  - Multi-step session initialization and wrap-up plumbing are exposed as deterministic subcommands (`bootstrap-session` and `finalize-session`) in `core/scripts/refine_controller.py` without breaking existing individual subcommands.
  - `tools/build_plugins.py` enforces a `24,000`-byte UTF-8 body ceiling on every generated `SKILL.md` file so future prompt edits cannot silently reintroduce truncation.

## US-40: Concurrent Sessions Through a Test-Time Queue and Per-Target Merge Queues

- **Profile:** VM & Environment Maintainer (`UP-2`).
- **Intent:** Several `auto-refine` sessions, possibly in different agent runtimes (Claude Code, Antigravity, Codex, OpenCode, Pi), refine different platforms on one machine at the same time. Their CPU-heavy test-time work must not run concurrently, and their merges onto the same branch must not race, without any session holding a lock that another session can deadlock on.
- **Contracts:**
  - The skill's own scripts put their test-time work (recording one case, extracting frames, preparing audit jobs) into the machine-global `test` queue, and the agent puts `full_test_command` into the same queue.
  - Landing a verified wave onto a branch goes through the merge queue for that repository and branch only.
  - Any agent runtime can submit a work item, wait on it with its own waiting tool, and see the queue's state with one command.
