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

## AR-6: Isolated-Keychain PKCS#12 Auto-Extraction and Bundled Release Secret Provisioning (`tools/setup_release_secrets.py`, `core/scripts/build_macos_probe.py`, `.github/workflows/release-macos-recorder.yml`)

- `tools/setup_release_secrets.py` eliminates redundant release secret inputs by reading the `Developer ID Application` Common Name and `10`-character `Team ID` directly from the PKCS#12 identity inside an isolated temporary keychain:
  - `inspect_keychain_signing_identity(keychain_path, identity_override="", team_id_override="")` verifies private key presence via `security find-identity`, inspects X.509 certificate subjects via `security find-certificate -a -Z -p` and `/usr/bin/openssl x509 -noout -subject -nameopt RFC2253`, selects `Developer ID Application:` (unless overridden), and extracts the `10`-character `OU` / parenthesized CN `Team ID`.
  - `inspect_p12_in_isolated_keychain(p12_bytes, passphrase="", identity_override="", team_id_override="")` creates and deletes an isolated temporary keychain under `tempfile.TemporaryDirectory()` without touching the user's default keychain or search list.
  - `parse_release_credentials_env(environ)` accepts either the single bundled `APPLE_RELEASE_CREDENTIALS` JSON secret or legacy flat secrets (`MACOS_SIGN_CERT_P12` with optional `MACOS_SIGN_CERT_PASSWORD`, plus either `APPLE_NOTARY_APPLE_ID` + `APPLE_NOTARY_APP_PASSWORD` or `ASC_API_KEY_P8` + `ASC_API_KEY_ID` + optional `ASC_API_ISSUER_ID`).
  - `prepare_ci_keychain(keychain_path, keychain_password, notary_profile, environ, validate_notary=False)` imports the `.p12`, configures `set-key-partition-list`, extracts `sign_identity` and `team_id`, stores notary credentials into the isolated keychain via `xcrun notarytool store-credentials`, and emits `RESOLVED_SIGN_IDENTITY` and `RESOLVED_TEAM_ID` for CI steps.
  - `build_bundle_payload(...)` and interactive CLI mode validate `.p12` and notary credentials locally inside an isolated temporary keychain (auto-inferring `key_id` from `AuthKey_<KEYID>.p8` when omitted) before writing `0600` JSON (`--dry-run-json`) or uploading `APPLE_RELEASE_CREDENTIALS` via `gh secret set`.
- `core/scripts/build_macos_probe.py` honors `AUTO_REFINE_MAC_NOTARY_KEYCHAIN` (and `--notary-keychain`) so `xcrun notarytool submit` reads credentials directly from the isolated temporary CI keychain via `--keychain`.

## AR-12: Exception-Safe Core Animation Inspection in iOS and macOS Continuity Probes (`core/probes/ios/AutoRefineContinuityProbe.m`, `core/probes/macos/AutoRefineMacContinuityProbe.m`)

- Both `inspectLayerSubtree` and `caAddAnimation` wrap `layer.presentationLayer` (`safePresentationLayer`), `[layer convertTime:toLayer:nil]` (`safeLayerConvertTimeToRoot`), `pres` visibility checks, and `hashLayer` property hashing inside Objective-C `@try/@catch (NSException *)`, falling back cleanly to model-layer traversal without aborting mask/sublayer recursion or the host process.
- `CAGradientLayer.locations` inspection validates `[loc isKindOfClass:[NSNumber class]]` before invoking `.doubleValue`.
