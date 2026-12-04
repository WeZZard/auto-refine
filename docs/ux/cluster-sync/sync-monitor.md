# UX-4: Cluster Sync Monitor Output

## Table Format (`--format table`)

```text
IMAGE    INSTANCE          GENERATION  REVISION  SYNC_STATUS  STALE
macos27  Mac-mini-M5-Pro   2           ev-002    synced       no
macos27  Mac-mini-M4-Pro   1           ev-001    lagging      yes (30.0h)

ELIGIBLE_LEASE_INSTANCES: Mac-mini-M5-Pro
ALERTS:
- [DRIFT] macos27 has out-of-sync nodes (lagging=Mac-mini-M4-Pro). Complete image sync on lagging nodes before opening general cluster scheduling.
- [STALE] macos27 node Mac-mini-M4-Pro has lagged for 30.0h (>= 24.0h).
```

- When `--format json` is selected (default), emit structured JSON containing `fully_synced`, `eligible_lease_instances`, `alerts`, and per-image `nodes` arrays.
- Every node whose `sync_status` is `lagging`, `missing`, or `unreachable` is excluded from `eligible_lease_instances`.
