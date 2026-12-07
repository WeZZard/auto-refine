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

## US-42: Machine-Local Test-Time Queue and Per-Target Merge Queues

- **Profile:** VM & Environment Maintainer (`UP-2`).
- **Intent:** Standalone single-machine users and local fallback sessions may run several `auto-refine` tasks across different agent runtimes on one Mac at the same time, so CPU-sensitive test-time workloads must run one at a time on the local host without false-negative animation drops and branch merges must serialize per merge target without deadlocks.
- **Contracts:**
  - The skill's local test-time scripts (`record_ios_probe.py record-case`, `record_macos_probe.py record-case`, `extract_frames.py`, and `prepare_audit_jobs.py` when extracting) queue themselves through the built-in machine-local `test` queue unless already inside a `test` work item or `AUTO_REFINE_QUEUE=off`.
  - Landing a verified wave onto a shared Git branch runs through the per-target `merge-<hash>` queue derived from the repository's common Git directory and target branch, isolating unrelated repositories and branches.
  - Any agent runtime can submit work items, wait non-blockingly or incrementally (`wait --timeout`), inspect status, cancel items, and query the host hardware identifier (`host-id`) without running a daemon or holding caller locks.

## US-43: Capability- and Exclusivity-Gated External Test-Time Offload Across macOS, iOS, and iPadOS

- **Profile:** VM & Environment Maintainer (`UP-2`).
- **Intent:** When running concurrent `macos`, `ios`, and `ipados` refinement tasks, `auto-refine` should discover external execution systems openly at prompt time against a standard capability and whole-host exclusivity contract, offload full build, recording, slicing, and regression test workloads to verified exclusive external workers without blocking on the local `test` queue, and fall back strictly to the local `test` queue whenever external resource exclusivity is unavailable or unguaranteed.
- **Contracts:**
  - Prompt-level capability discovery matches standard `capabilities` (`require: ["xcode", "simctl", "ci-idle"]` for `ios` and `ipados`; pre-authorized `virtual` image or `require: ["virtual", "xcode", "cua-driver", "ci-idle"]` for `macos`) together with `isolation: "exclusive"` (whole-host lock, control-host exclusion, and live telemetry checks) without hardcoding any single external provider inside Python scripts.
  - External providers that cannot guarantee whole-host resource exclusivity, or that return `CAPABILITY_UNAVAILABLE`, are never used for timing-sensitive tests and fall back immediately to the built-in local `test` queue; temporary `CAPACITY_BUSY` refusals enter a non-blocking wait (`retryAfterSeconds`) and retry.
  - Target preflight (`record_ios_probe.py doctor` and `record_macos_probe.py doctor`), symlink-safe workspace staging (`stage_workspace.py`), and zero-`ffmpeg` host path rebasing (`prepare_audit_jobs.py --rebase-only`) enable full remote execution and compact slice retrieval across all three Apple platforms.
