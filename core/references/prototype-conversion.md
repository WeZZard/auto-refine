# Prototype-to-App Conversion, Prototype Sync & Behavior-Driven Refinement

Use this runbook whenever a session converts a prototype or wireframe into an app, syncs edits from an updated prototype into an existing app, or refines an app while preserving its observed behaviors.

Internally, every `auto-refine` session follows one general model: **Source Artifact (`product_a` JSON field) + Verbatim Instructions → Target App (`product_b_target` JSON field)**. Refining an existing app without a separate prototype is the special case where the source artifact is the app's own initial state (`self_reference: true`) and the instruction is to improve it.

---

## 1. Natural-Language Intake & Internal Brief (`brief.json`)

- **Speak in the user's words, never internal jargon.** Users say things like *"I have an HTML wireframe. I want to build a macOS app based on this"*, *"I changed the wireframe. Bring the app up to date"*, or *"Here is my app. Keep refining it."* Never ask the user to name "Product A" or "Product B", and never expose raw internal JSON field names in conversation or reports. Refer to artifacts naturally (*"your wireframe"*, *"your prototype"*, *"your macOS app"*).
- **Infer every slot first; ask once only for missing facts.** Fill `<session_dir>/brief.json` via `session_brief.py init`:
  1. **Source artifact (`product_a`)**: `kind` (`html_wireframe`, `html_prototype`, `wireframe`, `prototype`, or `app`), `source_path`, `label`, and `self_reference` (`true` when refining the app alone).
  2. **Verbatim instructions (`instructions`)**: store the user's exact quotes word for word with timestamps (`--instruction "<exact quote>"`). **Never** paraphrase or condense user instructions into agent-rewritten prose; append new user rulings verbatim as they arrive.
  3. **Named references (`named_references`)**: products named in the user's instructions but not supplied as files (for example, *"inspired by Apple AirPort Utility"*). Recall or search the web for reference examples, save reference images under `<session_dir>/references/` with explicit source attribution, and register them via `--named-references-json`. Never treat a named reference as `product_a`.
  4. **Target platform, version & UI technology (`product_b_target`)**: record `platform` (e.g., `macOS`, `iOS`, `iPadOS`, `Web`), `version` (e.g., `27`, `26`, `ES2026`), and `ui_technology` (e.g., `AppKit`, `SwiftUI`, `UIKit`, `Mac Catalyst`, `React`). Never restrict the target to a hardcoded platform enum—for example, Mac Catalyst sets `platform: "macOS"`, `version: "<version>"`, `ui_technology: "Mac Catalyst"`.
  5. **Target project (`product_b_project`)**: repository/project path (existing or to be created from scratch) and optional `scenario_launch_template`.
  6. **Previous session (`previous_session_dir`)**: populated when syncing an edited prototype into an app built or refined in an earlier session.

```bash
python3 "$SKILL_SCRIPTS/session_brief.py" init \
  --session-dir "$session_dir" \
  --source-kind html_wireframe \
  --source-label "your wireframe" \
  --source-path "artifacts/design/studio.html" \
  --instruction "I have an HTML wireframe. I want to build a macOS app based on this." \
  --target-platform "macOS" \
  --target-version "27" \
  --ui-technology "AppKit"
```

---

## 2. Locking the Source Artifact

Lock the source artifact immediately at session start so edits the user makes to the working prototype while the session runs never shift the session's target:

```bash
python3 "$SKILL_SCRIPTS/session_brief.py" lock-source --session-dir "$session_dir" --update-brief
```

- For an HTML file or prototype folder, `lock-source` copies the file and its local relative assets into `<session_dir>/product-a/snapshot/` and records the aggregate SHA-256 in `brief.json` (`product_a.entry_path`, `product_a.sha256`).
- All captures and inspections during the session MUST read from `product_a.entry_path` inside `<session_dir>/product-a/`, never the live workspace file.

---

## 3. Dynamic Official Design Guideline Resolution

Do not rely on static summaries when a platform version introduces new design languages (for example, macOS 27 Liquid Glass vs. macOS 26).

1. Search the platform vendor's official documentation site for the exact `(platform, version, ui_technology)` combination (plus technology-specific vendor guides such as Apple's Mac Catalyst documentation when applicable). Check `.auto-refine/guidelines/<platform>-<version>/index.json` first and reuse cached pages when they already match the target version.
2. Save each retrieved official guideline page with its URL, retrieval timestamp, version, and SHA-256 via `session_brief.py save-guideline`:

```bash
python3 "$SKILL_SCRIPTS/session_brief.py" save-guideline \
  --guidelines-root .auto-refine/guidelines \
  --session-dir "$session_dir" \
  --platform "macOS" --version "27" --ui-technology "AppKit" \
  --title "Apple HIG — Materials & Liquid Glass" \
  --url "https://developer.apple.com/design/human-interface-guidelines/materials" \
  --content-file "$retrieved_md"
```

3. Reference these saved files in both builder briefs and `pair_audit_jobs.py` judge prompts so every verdict traces to the exact text consulted.

---

## 4. Fail-Closed Capture Capability Gate

Run `session_brief.py check-capabilities` during `preflight` before building or starting waves:

```bash
python3 "$SKILL_SCRIPTS/session_brief.py" check-capabilities --session-dir "$session_dir"
```

- For an HTML prototype or web target, `node` and `playwright` must be resolvable from the target workspace.
- For a native target app, a real hardware-input driver and synchronized screen recorder must exist and pass `doctor` (`ios`/`ipados` Simulator via `record_ios_probe.py`; `macos` via `record_macos_probe.py`).
- **Fail closed:** If `check-capabilities` exits non-zero (`12`), tell the user plainly which driver or recorder is unavailable for their target platform and **stop the process immediately** without improvising screenshot-only fallbacks.

---

## 5. Observing Source Behaviors (`behaviors.json`)

A wireframe or prototype is not a pixel-perfect skin demo. Finish lines and comparisons are governed by **observed behaviors** recorded in `<session_dir>/behaviors.json`.

1. **Operate and record the locked source (any prototype format):**
   - For HTML prototypes/wireframes, define scenarios and interactions in `<session_dir>/product-a/scenarios.json` and run `web_capture/html_capture.mjs`:

     ```bash
     node "$SKILL_SCRIPTS/web_capture/html_capture.mjs" --session-dir "$session_dir" --spec "$spec" --out "$session_dir/product-a/captures" --mode inventory
     node "$SKILL_SCRIPTS/web_capture/html_capture.mjs" --session-dir "$session_dir" --spec "$spec" --out "$session_dir/product-a/captures" --mode static
     node "$SKILL_SCRIPTS/web_capture/html_capture.mjs" --session-dir "$session_dir" --spec "$spec" --out "$session_dir/product-a/captures" --mode interaction
     ```

     In `interaction` mode, `html_capture.mjs` delivers real Playwright clicks/keys, pauses finite animations from `document.getAnimations()`, derives a `1 / fps` step grid from each animation's actual `endTime`, captures `before.png`, `t_NNNNms.png`, and `settled.png`, and writes `motion.json`.
   - For non-HTML prototypes (e.g., an existing app or interactive mockup), operate it through `ui-capture` with real input and slice its recording.
2. **Read the recording and write down observed behaviors (`interaction_pairs.py`):**
   - Initialize `behaviors.json` and register every behavior observed in the recording (`--origin recorded_operation`, requiring `--source-frames`), plus any behaviors explicitly stated in the prototype document (`--origin explicit_document`, requiring `--document-ref` or `--source-frames`):

     ```bash
     python3 "$SKILL_SCRIPTS/interaction_pairs.py" init-behaviors \
       --session-dir "$session_dir" --source-label "wireframe" --app-label "macOS app"

     python3 "$SKILL_SCRIPTS/interaction_pairs.py" upsert-behavior \
       --session-dir "$session_dir" \
       --behavior-id "device_panel_open" \
       --scenario-id "panel_open" \
       --pair-id "device_panel_open" \
       --origin recorded_operation \
       --aspect motion \
       --title "Opening a device's details panel" \
       --given "The Devices canvas is showing with no details panel open." \
       --when "You click the MacBook-Air device." \
       --then-source "A details panel slides in from the right edge and fades in over about 280 ms while the canvas stays still." \
       --source-frames "$session_dir/product-a/captures/panel_open/open_panel/before.png,$session_dir/product-a/captures/panel_open/open_panel/settled.png" \
       --motion-summary "slide 280 ms, fade 200 ms"
     ```

3. **Seven Principles for Writing Behaviors:**
   - **Any prototype format:** derive behaviors from a recording of an agent operating the prototype, plus explicit statements in the prototype document.
   - **User-visible language only:** describe what a person sees and does—never DOM tags, CSS class names (`.floating-inspector`), attribute selectors (`[role="tab"]`), or source symbols (`upsert-behavior` rejects leaked selectors while allowing quoted visible UI copy such as `"#general"`). Observed timings are evidence, not pixel/millisecond replication mandates.
   - **One trigger and one outcome (`Given` / `When` / `Then`):** keep each behavior atomic and independently verifiable.
   - **Record everything observed, including apparent wireframe shortcuts:** do not pre-filter instant closes or placeholder controls while writing the list; judges decide how each behavior translates under the user's instructions and platform guidelines.
   - **Consistent aspects:** cover `presence` (what appears/disappears), `placement`, `motion` (how it gets there over time), `copy` (visible text), and `state`.
   - **Cite exact frame evidence** on every recorded behavior (`--source-frames`) or explicit document anchor (`--document-ref`).
   - **Strict blind separation:** whoever observes the target app's behaviors MUST NOT see the prototype's behavior list or frames.

---

## 6. Building the App From Scratch (When No App Exists Yet)

When converting a prototype and no target app project exists yet (or screens are unbuilt):

1. **Assemble the Builder Brief** from `brief.json`, `inventory.json` (honoring optional `data-appkit` / `data-uikit` / `data-swiftui` / `data-native` hints when present in the HTML), `behaviors.json`, cached official vendor guidelines, named references, and (on re-sync) any app-only `divergences`.
2. **Create the native project and build every screen and interaction** in the target platform and UI technology.
3. **Implement DEBUG-only Scenario & Fixture Hooks** (`#if DEBUG` / debug-only launch flags) so paired captures compare like-for-like data:
   - Fixture data mode mirroring the prototype's sample data and reference clock without touching live user data or daemons;
   - Scenario launch flag (e.g., `-AutoRefineScenario <scenario_id>`) opening any named starting state;
   - Capture-condition overrides for appearance (`light`/`dark`), window/viewport size, and Reduce Motion.
   *(Setting the starting state via launch scenario is explicitly permitted by the Input Event Contract; the interaction under test itself MUST still use real hardware/synthesized input.)*
4. **Smoke-verify every scenario launches** and builds cleanly, populate `.auto-refine/config.json`, and enter the wave loop.

---

## 7. Paired Capture, Blind `behavior-observer` & Two-Judge `behavior-judge` Comparison

In sessions with a separate source artifact (`product_a.self_reference == false`):

1. **Link `interaction_pair` metadata on exploration steps** in `exploration_map.json` (and record any prototype interactions not yet wired in the app via `interaction_pairs.py upsert-unmatched` so unmatched interactions are always reported, never dropped).
2. **Capture the target app via `ui-capture`** inside an ephemeral lifecycle-owning host subagent performing the same real interaction on each active scenario, and verify frame freshness and input delivery via `verify_capture_integrity.py` (`check-inputs` and `check-stale`).
3. **Prepare blind observer + two-judge jobs** via `pair_audit_jobs.py prepare`:

   ```bash
   python3 "$SKILL_SCRIPTS/pair_audit_jobs.py" prepare \
     --session-dir "$session_dir" \
     --source-captures "$session_dir/product-a/captures" \
     --app-run-dir "$run_dir"
   ```

   *(Note: `pair_audit_jobs.py` automatically resolves the host platform's image read tool via `_autorefine/adapter_runtime.json` and fences artifact-derived descriptions inside `<untrusted_artifact_evidence>` tags. Do **not** infer expected motion from the app's source code before judging.)*
4. **Dispatch the blind `behavior-observer` subagent** using the opaque `observe_app_prompt` path emitted in `pair_audit_plan.json` (`pair_jobs/observer/obs_<hash>/observe_app_prompt.md`, which stages ONLY `app_*` frames with neutral timing/phase filenames in a stable opaque directory and uses opaque `obs_NN` trigger tokens so zero source filenames, scenario IDs, pair IDs, or `behavior_id` slugs leak) and record its plain-language observation via `interaction_pairs.py record-app-observation`. Re-run `pair_audit_jobs.py prepare` to emit the gated judge workspace under `pair_jobs/judges/<job_id>/`.
5. **Dispatch two independent read-only `behavior-judge` subagents** (`judge_1_prompt.md` and `judge_2_prompt.md`), each reading **1 PNG per turn** and returning structured JSON (`verdicts` with cited `source_NN` / `app_NN` frame filenames and normalized bounding-box `annotations`).
6. **Reconcile the two judges** via `pair_audit_jobs.py reconcile --judge1-json ... --judge2-json ...`:
   - Unanimous `implemented` or `missing` commits the verdict and normalized `annotations` immediately (direct `interaction_pairs.py record-verdict --status implemented` without prepared judge reconciliation is forbidden).
   - If either judge reports `capture_mismatch` (`exit 14`, `action: "recapture_required"`), `behaviors.json` reopens the behavior as `pending` without marking a false `missing` defect—fix the capture setup and re-record.
   - If the two judges disagree (`exit 11`, `action: "rejudge_once"`), `behaviors.json` immediately transitions to `under_review` and emits `judge_tiebreaker_prompt.md`; dispatch at most one fresh blind `behavior-judge` (`implemented | missing | inconclusive | capture_mismatch`) and pass `--tiebreaker-json` (where `inconclusive` commits `unresolved`).
7. **Fix `missing` behaviors**, attaching `--source-frame` to `exploration_map.py record-defect` (and `record-baseline`) so the offline report shows the source frame alongside `App Before` and `App After`.

---

## 8. Re-Syncing Edited Prototypes & App-Only Divergence Record

- **Recording app-only fixes (`record-divergence`):** Whenever native refinement introduces an intentional app-only improvement that differs from the prototype (for example, fixing toolbar clipping on compact widths or focus-ring insets), record it on `exploration_map.json`:

  ```bash
  python3 "$SKILL_SCRIPTS/interaction_pairs.py" record-divergence \
    --map "$session_dir/exploration_map.json" \
    --divergence-id "compact_toolbar_spacing" \
    --scenario-id "devices_canvas" \
    --path-id "devices_overview" \
    --defect-id "toolbar_clip" \
    --summary "Toolbar action pills collapse spacing cleanly at narrow window widths." \
    --backport-suggestion "Update the wireframe toolbar container min-gap at narrow widths."
  ```

- **Syncing after prototype edits (`sync-diff`):** In the new session, lock the edited prototype, re-capture its scenarios, update `behaviors.json`, and run:

  ```bash
  python3 "$SKILL_SCRIPTS/interaction_pairs.py" sync-diff \
    --prev-behaviors "$prev_session/behaviors.json" \
    --curr-behaviors "$session_dir/behaviors.json" \
    --prev-captures "$prev_session/product-a/captures" \
    --curr-captures "$session_dir/product-a/captures" \
    --prev-map "$prev_session/exploration_map.json" \
    --curr-map "$session_dir/exploration_map.json"
  ```

  Unchanged scenarios keep their `implemented` verdicts without redundant re-judging; only changed or newly added behaviors reopen as `pending`, and `divergences_on_changed_scenarios` warns the builder to preserve prior app-only fixes while the report lists all divergences for optional back-porting to the prototype.

---

## 9. Stop Rule & Deadline Extensions

- **Dual completion gate (`refine_controller.py check`):** When `behaviors.json` is active, a session finishes only when **every** observed behavior is `implemented` **and** the required round count or deadline cutoff is reached:
  - In `rounds` mode (no deadline), reaching `target_rounds` while behaviors remain unimplemented returns `continue` (`behaviors_incomplete`) until all observed behaviors are implemented.
  - When a wall-clock `cutoff` arrives first (`until` or `hybrid`), the deadline still stops the session: wrap up, commit verified work, and report `completion_status: "incomplete"` with the full `missing_behaviors` list.
- **Extending a session (`refine_controller.py extend`):** When the user asks to extend an active run, call `refine_controller.py extend --session-dir "$session_dir" --hours 4` (or `--until <time>` / `--add-rounds <N>`) so all recorded rounds and banked waves remain intact.
