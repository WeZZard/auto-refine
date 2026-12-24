# Prototype-to-Product Sync & Behavior-Driven Refinement

Internally, every `auto-refine` session follows one general model with two input categories (**prototype** or **product**) and two jobs:

1. **Synchronize a prototype to a product** (creating the product from scratch if it does not exist yet).
2. **Keep refining a product** (`source: {"kind": "product", "self_reference": true}`).

---

## 1. Natural-Language Intake & Internal Brief (`brief.json`)

- **Speak in the user's words, never internal jargon.** Users say things like *"I have a prototype. Build a macOS app from it"*, *"I edited the prototype. Bring the app up to date"*, or *"Keep refining this app."* Never expose raw internal JSON field names (`source`, `destination`, `self_reference`) in conversation or reports.
- **Two clean schemas, zero tech or runtime enums:**
  - **Prototype (`source` in Job 1):** `{"kind": "prototype", "paths": ["/abs/path/..."]}` (no `name`, no `runtime`, no `platform`).
  - **Product (`destination` in Job 1 & 2):** `{"kind": "product", "name": "...", "project_path": "...", "target": "...", "platform": "...", "version": "..."}` (`version` optional; UI technology comes from the user's project codebase or verbatim `instructions`).
  - **Self-reference shortcut (Job 2):** `{"kind": "product", "self_reference": true}` points straight to `destination`.
- **Driver selection via natural-language understanding:** Choose between the three supported drivers — **Web (`playwright`)**, **macOS (`cua-driver`)**, and **iOS/iPadOS (`ios-simulator`)** — from `source.paths`, `source.kind`, and `destination.platform`. Ask once only when multiple targets in a workspace make the product ambiguous or when a stop boundary is missing.
- **Verbatim instructions & named references:** Store every user quote word for word in `instructions[]` (`--instruction "<exact quote>"`), never paraphrased. Record third-party visual references mentioned by name in `named_references[]` (never as `source`).

```bash
python3 "$SKILL_SCRIPTS/autorefine.py" session init-brief \
  --session-dir "$session_dir" \
  --source-kind prototype \
  --source-path "artifacts/design/studio.html" \
  --source-path "artifacts/design/mock.json" \
  --instruction "Build a macOS 27 AppKit app from this prototype." \
  --destination-name "Computer" \
  --project-path "/abs/path/to/repo" \
  --destination-target "ComputerMac" \
  --destination-platform "macOS" \
  --destination-version "27"
```

---

## 2. Locking Source, Per-Target Baselines & Run Index (`manifest.json`)

- **Lock source paths immediately:** `autorefine.py session lock-source --session-dir "$session_dir"` copies all `source.paths` (plus local relative HTML/CSS assets) into a content-addressed immutable snapshot directory `<session_dir>/source/snapshots/<sha256[:16]>/`, publishes `<session_dir>/source/lock_manifest.json` (pure JSON pointer, zero symlinks), and synchronizes `brief.json` under the source-lock mutex. Identical-digest re-locks verify the existing snapshot's on-disk tree hash and rebuild it if missing or damaged, while manifest write failures leave the previous snapshot intact. All prototype inspection and capture during the session MUST read from the locked snapshot.
- **Per-target committed baseline (`<product_root>/.auto-refine/baselines/<target>-<platform>.json`):**
  - Ephemeral per-run files under `.auto-refine/runs/<session_id>/` stay gitignored and are indexed by `<session_dir>/manifest.json` (`brief`, `state`, `source_lock`, `environment`, `data_schema`, `datasets`, `data_flow`, `behaviors`, `exploration_map`, `defects`, `capture_runs`, `report`, plus `baseline_ref`).
  - Committed per-target baselines store clustered Git `source.repos[]` (`remote`, `commit`, `dirty`, `paths`, per-file SHA-256 `files`) + `standalone_files`, destination `commit` + `watch_paths`, `completed`, `pending_items`, and product-only `divergences[]`.
  - Check incremental build scope at session start via `autorefine.py session diff-baseline --session-dir "$session_dir"`, which runs path-scoped `git diff <commit> -- <paths>` on both prototype repos and destination `watch_paths`, plus carried `pending_items` and OS version changes.
  - Record intentional product-only fixes that differ from the prototype in the committed baseline via `autorefine.py session record-divergence --baseline <baseline.json> ...` so future syncs preserve them and surface back-port suggestions.
- **Truth precedence:** (1) Observed live prototype behavior, (2) verbatim user instructions, (3) observed environment controls and data flow, (4) optional user stories or docs (supplementary context only — never required, and live observed behavior always wins on conflict).

---

## 3. Official Versioned Platform Guidelines & Capability Gate

1. Search the platform vendor's official documentation for the exact `(platform, version)` target (reusing matching cached pages under `.auto-refine/guidelines/<platform>-<version>/`) and save retrieved pages via `autorefine.py session save-guideline`.
2. Verify capture readiness via `autorefine.py session check-capabilities --session-dir "$session_dir"` (passing `--source-driver` / `--destination-driver` when NLU selects a non-obvious driver). **Fail closed** if any required driver or recorder is unavailable.

---

## 4. Prototype Study & Identification Criteria

Operate the locked prototype directly and write four focused JSON files under `<session_dir>/source/` (auto-indexed by `manifest.json`; omit `data_schema.json`, `datasets/`, and `data_flow.json` only when the prototype has no domain mock data).

### 4.1 Identifying Environment Controls (`source/environment.json`)

- Identify controls that change surrounding context rather than user domain data—such as appearance, window size, orientation, dynamic type, reduced motion, locale, network state, simulated clock, user role, or prototype debug toggles.
- Use standard keys (`device`, `appearance`, `window_size`, `orientation`, `dynamic_type`, `reduce_motion`, `locale`, `network`) and add prototype-specific controls alongside them.
- Record each control's `id`, `kind` (`switch`, `slider`, `option`, `parameter`), allowed values or range, and default.
- Test the default state first, sweep each control's boundary values, and test pairwise combinations only where controls interact.

### 4.2 Identifying Data Schema (`source/data_schema.json`)

- Inspect all mock data in the locked source (inline fixtures, JSON files, store defaults, preview data, and mock handlers).
- Include domain entities and workspace state; exclude transient UI state such as hover, open popovers, or animation progress.
- Write a standard JSON Schema (Draft 2020-12) covering required fields, nullable fields, enums, bounds, and reusable `$defs` entities.

### 4.3 Identifying Datasets (`source/datasets/<id>.json`)

- Create one compact dataset per state that changes visible layout or behavior: `empty`, `standard`, `dense`, `edge_copy` (long text, missing optional fields, RTL), and `error_or_pending`.
- Validate every dataset against `data_schema.json`. For large product databases, store a compact seed preset instead of raw rows.
- In the destination product, look for an existing mock-data loader (launch flags, environment variables, debug menus, or preview fixtures) before adding a new debug hook.

### 4.4 Identifying Data Flow (`source/data_flow.json`)

- Record each flow as `trigger` (`dataset_load`, `user:<action>`, `env.<control>`, or `async:<event>`), `reads` and `writes` (JSON Pointers into `data_schema.json`), and `drives_ui` (the visible UI effect).
- Verify each flow by operating the running prototype across environments and datasets, not by reading code alone.
- Cover initial load, user edits, environment-dependent behavior (such as offline queueing), and loading or error recovery; skip pure styling transitions.

### 4.5 Identifying Screen Behaviors (`behaviors.json`)

- Write each behavior as an atomic `Given / When / Then` statement in plain user-visible language across five aspects: Presence, Placement, Motion, Copy, and State (never DOM tags, CSS selectors, or code symbols).
- Link each behavior to its `edge_id` in `exploration_map.json`, active `environment`, `dataset_id`, and captured frames.
- Record mid-flow environment and dataset changes (window resize, appearance toggle, rotation, dataset swap) the same way as clicks and keys.
- Record everything observed in the live source without pre-filtering shortcuts; observed behavior overrides stale docs or user stories.
- On incremental sync runs, record only the behaviors inside this run's incremental scope (plus carried `pending_items`); `behaviors.json` stays ephemeral and is never committed to Git.

```bash
python3 "$SKILL_SCRIPTS/autorefine.py" behaviors init --session-dir "$session_dir"
python3 "$SKILL_SCRIPTS/autorefine.py" behaviors upsert \
  --session-dir "$session_dir" \
  --behavior-id "device_panel_open" \
  --edge-id "e1" \
  --title "Opening a device's details panel" \
  --environment-json '{"appearance":"light","window_size":"1280x800","network":"online"}' \
  --dataset-id "standard_devices" \
  --given "The workspace is online with standard_devices loaded." \
  --when "You click the MacBook-Air device." \
  --then-source "A details panel slides in from the right edge and fades in smoothly while the canvas stays still." \
  --source-frames "$session_dir/source/captures/e1/before.png,$session_dir/source/captures/e1/settled.png" \
  --motion-summary "slide 280 ms, fade 200 ms"
```

---

## 5. Building or Loading Mock Data in the Destination Product

1. Assemble the builder brief from `brief.json`, `source/{environment.json,data_schema.json,datasets/,data_flow.json}`, `behaviors.json`, cached official vendor guidelines, named references, and committed baseline `divergences[]`.
2. If the destination product already exists, inspect it first for an existing mock-data loader (launch flags, environment variables, debug menu, seed script, or preview store) and reuse it directly before introducing `#if DEBUG` hooks.
3. If no product exists yet, create the project matching the user's repository conventions or verbatim instructions, build every screen and interaction, wire lightweight `#if DEBUG` dataset and environment hooks mirroring `environment.json` and `datasets/`, smoke-verify launches, and enter the wave loop.

---

## 6. Paired Capture, Blind `behavior-observer` & Two-Judge `behavior-judge` Comparison

In Job 1 sessions (`source.kind == "prototype"`):

1. Capture the destination product via `ui-capture` using real user input, and attach captures to the matching edges in `exploration_map.json` (`record-capture`).
2. Prepare blind observer and gated two-judge jobs grouped by `edge_id`:

   ```bash
   python3 "$SKILL_SCRIPTS/autorefine.py" audit prepare \
     --session-dir "$session_dir" \
     --source-captures "$session_dir/source/captures" \
     --app-run-dir "$run_dir"
   ```

3. Dispatch the blind `behavior-observer` subagent using the opaque `observe_app_prompt` path from `pair_audit_plan.json` (seeing ONLY `app_*` frames and opaque `obs_NN` trigger tokens) and record its plain-language observation via `autorefine.py behaviors record-app-observation` (recording a changed observation atomically resets any prior verdict and `review_state` to `pending`). Re-run `autorefine.py audit prepare` to emit the gated `judge_1_prompt.md`, `judge_2_prompt.md`, and per-behavior `evidence_revisions`.
4. Dispatch two independent read-only `behavior-judge` subagents (reading 1 PNG per turn and echoing each behavior's exact `evidence_revision` in their verdict JSON) and reconcile via `autorefine.py audit reconcile --judge1-json ... --judge2-json ...` (or `--evidence-revision <rev>` with scalar `--judgeN-verdict` flags). Reconciliation runs inside one `BehaviorLedger` transaction, validates `--map` containment within the session root before mutating anything, strictly enforces matching `evidence_revision` on every judge verdict, and supports idempotent retry if map sync fails transiently:
   - Unanimous `implemented` or `missing` commits the verdict and refreshes the linked edge status in `exploration_map.json`.
   - `capture_mismatch` (`exit 14`) reopens the behavior as `pending` for re-capture instead of recording a false `missing` defect.
   - Disagreement (`exit 11`) transitions the behavior to `under_review` and emits `judge_tiebreaker_prompt.md` for at most one fresh blind tiebreaker judge.
5. Record every `missing` behavior or visual issue in `<session_dir>/defects.json` via `autorefine.py defects record`, fix, re-capture, and re-verify until passing.
