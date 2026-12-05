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

## AR-13: Lossless `SKILL.md` Partitioning, Controller Session Helpers, and 24 KB Build-Time Enforcement (`core/prompts/auto-refine.skill.md`, `core/references/`, `core/scripts/refine_controller.py`, `tools/build_plugins.py`)

```mermaid
flowchart LR
    P["core/prompts/auto-refine.skill.md (concise orchestration)"] --> B["tools/build_plugins.py"]
    R["core/references/*.md (detailed runbooks)"] --> B
    C["core/scripts/refine_controller.py (bootstrap-session, finalize-session)"] --> B
    B --> G{"enforce_skill_body_budget <= 24,000 bytes"}
    G -->|Pass| OUT["plugins/antigravity, plugins/claude-code, plugins/codex"]
    G -->|Fail| ERR["ValueError: fail closed"]
```

- `tools/build_plugins.py` defines `SKILL_BODY_MAX_BYTES = 24000`, `measure_skill_body_bytes(skill_md)` (measuring UTF-8 byte length of the stripped body after the closing YAML frontmatter `---` delimiter), and `enforce_skill_body_budget(skill_md, label, max_bytes=SKILL_BODY_MAX_BYTES)`, failing closed during `build_into()` and `--check` whenever any rendered `SKILL.md` body exceeds the ceiling.
- `core/scripts/refine_controller.py` adds two backward-compatible orchestration subcommands using lazy sibling imports from `core/scripts/`:
  - `bootstrap-session` validates `.auto-refine/config.json`, resolves product/platform/device defaults, allocates `<session_dir>/run-1/` via `record_ios_probe.init_session_and_run()`, writes `<session_dir>/state.json` plus `.auto-refine/active_session.json` and `.auto-refine/.gitignore`, optionally initializes `<session_dir>/exploration_map.json` when `--root-screen` is provided, and prints one consolidated JSON payload.
  - `finalize-session` resolves the active session, validates `<session_dir>/exploration_map.json` when present (exiting `2` on invalid maps), builds the offline report via `build_report.build_report()`, ensures the singleton HTTP server via `serve_reports.ensure_server()` unless `--no-serve` is set, and returns one consolidated status JSON object.
- Reference partitioning moves complete protocol runbooks and edge-case details into `core/references/macos-vm-setup.md` (`## 0. Pre-Run Gate (CK-1 & CK-2) & Re-Prompt Briefing Protocol`), `core/references/continuity-probe.md` (Section 3 relay extraction hygiene), and `core/references/comparison-report.md` (Section 1 Accessibility Tree annotation preference and `--status fail` retry logging), keeping `core/prompts/auto-refine.skill.md` focused on top-level control flow, mandatory invariants, and explicit reference pointers.

## AR-14: Machine-Global Test-Time Queue and Per-Target Merge Queues (`core/scripts/work_queue.py`)

```mermaid
flowchart LR
    S1["Session A (any runtime)"] -->|submit| Q["test queue (FIFO, one slot)"]
    S2["Session B (any runtime)"] -->|submit| Q
    Q -->|one at a time| R["detached runner: runs the command, writes log and result"]
    S1 -->|wait / status| R
    M1["Session A"] -->|submit| MQ1["merge queue: repo X, branch main"]
    M2["Session C"] -->|submit| MQ2["merge queue: repo Y, branch main"]
```

- **Queues.** A queue is a directory under the queue root: `$AUTO_REFINE_QUEUE_ROOT`, else `~/Library/Application Support/AutoRefine/queues` on macOS, else `${XDG_STATE_HOME:-~/.local/state}/auto-refine/queues`. The `test` queue is machine-global. A merge queue is `merge-<hash>`, where `<hash>` is derived from the real path of the target repository's common git directory and the target branch, so worktrees of one repository share their target's queue and different targets never share one.
- **Work items.** A work item is one command with its working directory, inherited environment, label and time limit. It is stored as `items/<seq>.json`; its output goes to `items/<seq>.log`. Its ID is `<queue>.<seq>`, so `wait` and `status` need only the ID.
- **Ordering and the slot.** Sequence numbers are allocated under a short `flock` on `queue.lock` that is never held while a command runs. Each item gets its own detached runner process (new session, so a caller's tool-call timeout cannot kill it). A runner starts its command only when, under `queue.lock`, its item is the oldest `queued` item and no item is `running`.
- **Recovery.** A runner refreshes a heartbeat every 2 seconds. An item whose runner process is gone or whose heartbeat is older than 30 seconds is marked `abandoned` by whichever process looks next. An item that exceeds its time limit (default 3600 s for `test`, 1800 s for merge queues; `0` disables) has its process group terminated and ends as `timeout` with exit code `124`. Finished items older than 24 hours are deleted.
- **Nesting.** A running item exports `AUTO_REFINE_QUEUE_ITEM=<queue>`. `run` into the same queue from inside it runs the command inline; `submit` into the same queue from inside it fails with exit code `2`. This removes the nested-wait deadlock.
- **CLI.** `submit` prints the item ID and returns at once; `wait <id>` streams the item's log, returns the command's exit code, and is safe to repeat (exit `75` if its own `--timeout` expires while the item continues); `run` is `submit` plus `wait`; `status [<id>]` prints the queue or one item as JSON; `cancel <id>` stops or removes an item. `--merge-target <repo> <branch>` selects a merge queue; otherwise the queue is `test`.
- **Skill integration.** `record_ios_probe.py record-case`, `record_macos_probe.py record-case`, `extract_frames.py` and `prepare_audit_jobs.py` re-run themselves through the `test` queue via `work_queue.ensure_queued()` unless already inside a `test` item or `AUTO_REFINE_QUEUE=off`. The agent submits `full_test_command` to the `test` queue and waits with its runtime's waiting tool. Work that runs inside a remote VM guest is not queued on the host.
