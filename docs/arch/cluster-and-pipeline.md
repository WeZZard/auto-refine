# Architecture: Cluster Sync Auditing and Backlog Refinements

## AR-4: Provider Scope Isolation and Cluster Sync Auditing (`record_macos_probe.py`)

```mermaid
flowchart TD
    E["save_local_env_config()"] --> S{"provider_scope changed?"}
    S -->|Yes on unverified key| R["Reset last_doctor_status=None & set migration_recheck_required=True"]
    S -->|No| K["Preserve per-target doctor verification state"]
    C["Cluster Catalog / Node Probe JSON"] --> A["audit_cluster_sync()"]
    A --> F["Classify nodes: synced / lagging / missing / unreachable"]
    F --> L["eligible_lease_instances = synced nodes only + alerts"]
```

- `_infer_provider_scope(mode, vm_provider)` maps cluster orchestrators (`mcp-relay`, `relay`, `cluster`, `machctl`, `machine-service`, or matching prefixes) to `"cluster"` and standalone hypervisors (`tart`, `utm`, `parallels`, `vmware`, etc.) to `"single-host-vm"`.
- Target keys include `provider_scope` so single-host VM verification never carries over when migrating to a cluster target.
- `audit_cluster_sync()` accepts relay catalog exports (`applications` + `instances` or `images` + `nodes`) as well as flat node lists, computes per-node generation/revision parity and staleness age against `stale_hours`, emits explicit drift/staleness alerts, and returns `eligible_lease_instances`. `rank_cluster_images()` can derive sync metrics directly from node lists when explicit `synced_nodes`/`total_nodes` counts are absent.

## AR-5: Single-Pass Frame Extraction, Window Preservation, and Controller Ergonomics

- `extract_frames.extract_frame_slice()` uses `select='between(n,start,end)',setpts=N`, while `extract_frames.extract_coded_frame_set(video_path, out_dir, coded_indices)` coalesces contiguous runs into `between(n,a,b)` / `eq(n,k)` filter expressions so one `ffmpeg` pass decodes all unique continuity and settled frames per case video before `link_or_copy_file()` places them into `slices/<case_id>/...`.
- `extract_frames.py` CLI emits a `"frames"` metadata array inside `frame_map.json` (`frame_index`, `filename`, `coded_index`, `pts_sec`, `pict_type`, plus `diff_l1` when available).
- `archive_wave.py` supports `--preserve-window-dirs` (`preserve_window_dirs=True`) to retain `audited/<case_id>/<window>/frame_XXXXX.png` while preserving default `audited/<case_id>/frame_XXXXX.png` for existing callers.
- `refine_controller.py` supports `start-round` (recording start timestamps under `active_rounds` so `record-round` derives elapsed `duration_sec` automatically when `--duration-sec` is omitted), `--state-file` as an alias for `--state`, `.auto-refine/active_session.json` active pointer discovery when neither `--state` nor `--session-dir` is passed, and `--validate-audited-frames` existence checks.
- `record_ios_probe.py` and `record_macos_probe.py` `init-session` auto-read `.auto-refine/config.json` (or `--project-config`) for default `--product`, `--platform`, and `--device`.
