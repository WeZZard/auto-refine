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

## AR-14: Machine-Local FIFO Test-Time Queue, Hardware Host-ID Inspection, and Per-Target Merge Queues (`core/scripts/work_queue.py`)

```mermaid
flowchart LR
    S1["Local Session A (any runtime)"] -->|submit / ensure_queued| TQ["Local test queue (1-slot FIFO)"]
    S2["Local Session B (any runtime)"] -->|submit / ensure_queued| TQ
    TQ -->|one at a time| RN["Detached runner with 2s heartbeat and timeout"]
    S1 -->|wait / status| RN
    M1["Session A (worktree 1)"] -->|submit| MQ1["Merge queue: repo X, branch main"]
    M2["Session C (repo Y)"] -->|submit| MQ2["Merge queue: repo Y, branch main"]
```

- **Queues (`work_queue.py`):** Each queue is stored as a directory under `$AUTO_REFINE_QUEUE_ROOT`, or `~/Library/Application Support/AutoRefine/queues` on macOS, or `${XDG_STATE_HOME:-~/.local/state}/auto-refine/queues` elsewhere. The `test` queue is machine-local for all workloads executing on the local host (including local single-host VMs). Each merge queue is named `merge-<hash>`, where `<hash>` hashes the real path of the target repository's common Git directory and the target branch so worktrees of one repository share a merge queue while distinct targets never collide.
- **Work Items and Slot Ordering:** Each work item captures a command, working directory, inherited environment, label, and time limit in `items/<seq>.json` with output streamed to `items/<seq>.log`, identified by `<queue>.<seq>`. Sequence numbers and slot promotion run under a short `fcntl.flock` critical section on `queue.lock` that is never held while a command executes, and each item runs inside its own detached session runner process so caller tool timeouts never terminate running tests.
- **Liveness, Recovery, and Nesting:** Each runner updates a heartbeat file every 2 seconds, and any item whose runner process exits or whose heartbeat is stale for more than 30 seconds is marked `abandoned` (exit `69`) and cleared for the next queued item. Commands exceeding their time limit (default `3600` seconds for `test`, `1800` seconds for merge queues, `0` disables) terminate their process group and exit `124`. Inside a running item, `AUTO_REFINE_QUEUE_ITEM=<queue>` causes nested `run` into the same queue to execute inline and nested `submit` to fail with exit `2`.
- **Hardware Host Identity (`host-id`) and Integration:** `host_machine_id()` reads the macOS hardware UUID (`IOPlatformUUID`) via `libSystem.B.dylib` `gethostuuid()` inside standard sandboxes without creating queue directories, and `work_queue.py host-id` outputs `{"host_id": ..., "platform": ...}`. Local `record_ios_probe.py record-case`, `record_macos_probe.py record-case`, `extract_frames.py`, and non-rebase `prepare_audit_jobs.py` calls re-run themselves through `test` via `work_queue.ensure_queued()` unless `AUTO_REFINE_QUEUE=off` or already inside a `test` item, while tasks offloaded to verified `exclusive` external workers execute outside the local `test` queue.

## AR-16: Capability- and Exclusivity-Gated External Offload, iOS/iPadOS Read-Only Doctor, Symlink-Safe Staging, and Zero-`ffmpeg` Audit Plan Rebasing (`core/scripts/record_ios_probe.py`, `core/scripts/stage_workspace.py`, `core/scripts/prepare_audit_jobs.py`)

```mermaid
flowchart TD
    D["Open Prompt Discovery (capabilities + isolation: exclusive)"] --> G{"Whole-host exclusive isolation guaranteed?"}
    G -->|No or CAPABILITY_UNAVAILABLE| L["Local fallback: execute through built-in test queue (AR-14)"]
    G -->|Yes| A{"Worker available now?"}
    A -->|CAPACITY_BUSY| W["Non-blocking wait (retryAfterSeconds) and retry"]
    W --> A
    A -->|Exclusive lease granted| ST["stage_workspace.py pack -> external guest unpack"]
    ST --> DR["Guest read-only doctor (record_ios_probe.py / record_macos_probe.py)"]
    DR --> EX["Guest compile + record-case + prepare_audit_jobs.py + full_test_command"]
    EX --> RB["Host extract run-N -> prepare_audit_jobs.py --rebase-only (<10ms, no queue)"]
    RB --> AU["Host blind visual-auditor + build_report.py + merge queue"]
```

- **Capability and Exclusivity Gate:** Prompt-level discovery evaluates available external execution capabilities against the standard `capabilities` contract (`require: ["xcode", "simctl", "ci-idle"]` for `ios` and `ipados`; pre-authorized `virtual` image or `require: ["virtual", "xcode", "cua-driver", "ci-idle"]` for `macos`) together with `isolation: "exclusive"` (whole-host lock, control-host exclusion, `cpu_busy_pct < 35%`, healthy memory/thermal state, and `ci-idle`). External providers that cannot guarantee whole-host exclusivity or return `CAPABILITY_UNAVAILABLE` are rejected immediately in favor of local execution through `AR-14`, whereas temporary `CAPACITY_BUSY` refusals enter a non-blocking wait for `retryAfterSeconds`.
- **Read-Only iOS/iPadOS Preflight (`record_ios_probe.py doctor`):** `run_ios_doctor()` runs read-only without queueing or booting simulators, reports `host_id` and `capabilities`, and verifies `xcrun` / `xcodebuild` / `simctl` (exit `11`), `clang` and `iphonesimulator` SDK (exit `17`), `ffmpeg` and `ffprobe` (exit `12`), and available iOS/iPadOS Simulator runtimes and matching devices (exit `16`, supporting `--platform ios|ipados`, `--device`, and `--require-booted`). `record_macos_probe.py doctor` also emits `host_id` in its JSON report.
- **Symlink-Safe Source Staging (`core/scripts/stage_workspace.py`):** `pack` creates a single regular `.tar.gz` archive excluding `.git/`, `.auto-refine/`, `.auto-refine-runtime/`, `DerivedData/`, `.build/`, `__pycache__/`, and `.DS_Store`, dereferencing intra-repo symlinks into regular files, rejecting symlinks that escape the repository root, and optionally bundling skill `scripts/` and `probes/` under `.auto-refine-runtime/`. `unpack` validates every tar member against traversal, absolute paths, and non-regular link/device types before extracting.
- **Zero-`ffmpeg` Host Path Relocation (`prepare_audit_jobs.py --rebase-only`):** `prepare_audit_jobs()` writes portable `rel_path` fields alongside `path` in every frame entry of `audit_plan.json`. Running `prepare_audit_jobs.py --rebase-only --run-dir <host_run_dir>` bypasses `work_queue.ensure_queued()` and `ffmpeg`/`ffprobe`, rewrites `plan["run_dir"]` and every frame's `path` to `os.path.abspath(host_run_dir)`, rejects `..` traversal, and verifies every referenced PNG exists on disk.
