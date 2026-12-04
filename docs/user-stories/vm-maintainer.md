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
