# AR-17: Product A + Instructions → Product B

Status: proposed design, not built. It extends `auto-refine` so a session can build Product B from Product A plus the owner's instructions, and judge B against both.

## Goal

The user's words (2026-12-10):

> "My thesis is that the other refine skill could be reframed into a product: A plus instructions, then come to product B. The product here just means the product, not something that we sell in the market, just something produced by other people or AI."

> "We just have those evaluators, those checkers, those judges to help us judge the quality of this app. Previously we judged for difference but currently we just inject what to judge into the process of judgment."

> "I just count on the model being able to read and see this animation and understanding what to build for the Product B when the Product A is classified as an HTML wireframe prototype and with the custom instructions what it needs to align with."

## Model

- **Product A** is existing work. Each Product A has a kind: an HTML wireframe or prototype, an earlier build of B, or another app.
- **Instructions** are the owner's words, kept verbatim. For example: "follow macOS 27 Liquid Glass design guidelines and macOS HCI design guidelines", "inspired by Apple AirPort Utility's UI".
- **Named references** are products the instructions name but do not supply, such as Apple AirPort Utility. The agent recalls them or searches the web for examples. Example images it finds are attached to builder briefs and judge jobs, labelled with their source. They are never treated as Product A.
- **Product B** is the product the session builds and refines.
- **Judges** are the blind `visual-auditor` agents. They receive the kind of A, the instructions, and A's and B's frames for one interaction at a time. They decide what carries over from A and what B may do differently.
- **Today's refine loop is the special case.** In that case A is B's own first capture and the only instruction is "improve".

## Evidence

A blind experiment on 2026-12-10 tested this model on a macOS app under development (`.troubleshooting/2026-12-10-17-35-00Z-reference-motion-blind-experiment.md`, gitignored).

- **Setup:** two judges received the kind of A and the owner's earlier instructions, which did not mention the panel's motion. The brief listed motion as one of four categories to judge. It also noted that B's recorder wrote no frame for 3.7 s after the change, which is how its frames were captured.
- **Test case:** both judges failed the app's detail panel close, which happens in one frame where the wireframe slides and fades the panel out.
- **Control case:** both judges passed the macOS sheet animation, where the wireframe closes the sheet instantly.
- **Limit:** the sample is 2 judges × 2 cases.

The judges succeeded only because both sides were captured through the same interaction as timed frame sequences. The earlier sessions that missed the panel captured it only as settled screenshots. One of them recorded probe logs and frame slices, but only for the CRT animations.

## Design by stage

### 1. Session setup

- **Config:** `.auto-refine/config.json` gains a `product_a` block. It holds the kind, the location, and the capture adapter.
- **Instructions:** the config also gains `instructions`, a list of the owner's verbatim quotes, each with its date. The orchestrator never paraphrases them.
- **Charter:** the ledger's Design Charter quotes the instructions. Any interpretation is labelled as the agent's.
- **No Product A:** a session without `product_a` runs today's refine loop unchanged.

### 2. Exploration map

- **Pairs:** each exploration step may carry an `interaction_pair`.
  - It holds the Product A interaction, for example "click `.inspector-close-btn`", and the Product B interaction, for example "press Esc".
  - It also holds the input path used on each side: pointer, keyboard, or accessibility press.
- **Unmatched interactions:**
  - An interaction on A with no counterpart on B is recorded as unmatched. Unmatched interactions are reported, never dropped.
  - An interaction on B with no counterpart on A is allowed.
- **Defects:** pair-level defects reuse `record-defect` with categories `static` and `motion`.

### 3. Capture

Both sides are captured through the real interaction, never by launching straight into the end state. Each capture is a timed frame sequence anchored on the input timestamp.

- **Product A, HTML:**
  - A Playwright adapter sends the real click or key.
  - It pauses every finite animation from `document.getAnimations()` and seeks each one on a 1/30 s grid, taking a screenshot at each step.
  - It writes the running animations (target, property, duration, easing) to `motion.json`.
- **Product B:**
  - The existing recorder (`record-case`) records video.
  - The driver stamps each input on the recorder's clock (`CLOCK_UPTIME_RAW`).
  - Frames run from the last frame before the input until the screen stays unchanged for a settle period.
- **Input path:** each capture records the input path it used. An accessibility press bypasses the app's event loop, so the report states it.

### 4. Judging

- **One interaction per job:** a judge job holds one interaction pair. The judge receives:
  - the kind of A;
  - the instructions, verbatim;
  - A's frames and B's frames, with times relative to the input;
  - capture notes, such as "B's recorder writes a frame only when the screen changes".
- **The question is generic:** judge appearance, layout, behavior and motion, and decide what should carry over from A.
- **No expectation from source code:** in sessions with a Product A, the orchestrator no longer infers expected motion from B's source code. Step 3.3 of the skill then uses the source only to locate a defect after a judge reports it. Sessions without a Product A keep today's Step 3.3.
- **Two judges per pair:** two judges review each pair independently. A disagreement is re-judged once. If they still disagree, it is reported as unresolved. This doubles the audit cost of paired interactions.

### 5. Report

- Each defect card shows Product A, Before and After side by side.
- Each Entrance Overview shows Product A's frame next to Product B's.

### 6. Coverage

- `finalize-session` and `exploration_map.py summary` list every interaction pair with its state: judged, not captured, or unmatched.
- A motion count of zero is reported together with the number of pairs judged. "Never examined" therefore cannot read as "clean".

## Boundaries

- **Read-only:** the session never modifies Product A.
- **No forced replication:** the judges decide what carries over. The design never requires pixel matching.
- **No permission workarounds:** the session never grants TCC permissions and never writes the TCC or replayd stores. When an input path is unavailable on a guest, it uses another path and reports which one.
- **Refine loop unchanged:** sessions without a Product A behave as today.

## Module plan

The candidate host files are already over 600 non-test lines:

| File | Non-test lines |
|---|---|
| `exploration_map.py` | 1,969 |
| `refine_controller.py` | 940 |
| `prepare_audit_jobs.py` | 848 |
| `build_report.py` | 8,091 |

So the new behaviour goes into new modules, wired into those files with thin calls:

1. `core/scripts/interaction_pairs.py`: the pair schema, validation, and coverage summary. `exploration_map.py` and `refine_controller.py` call it.
2. `core/scripts/pair_audit_jobs.py`: builds the per-pair judge jobs from both captures. `prepare_audit_jobs.py` is left as is.
3. `core/scripts/product_a_capture/html_capture.mjs`: the Playwright adapter. It needs Playwright from the target project; the plugin's scripts stay standard-library Python.
4. `core/scripts/report_product_a.py`: the Product A column for the report. `build_report.py` calls it.
5. `core/references/product-a-to-product-b.md`: the runbook. It keeps the rendered `SKILL.md` under its 24,000-byte ceiling.
6. `core/prompts/visual-auditor.body.md`: a section for paired-interaction jobs.

## Acceptance

- **Fixture pair:** the plugin ships a self-contained fixture with two HTML pages.
  - Product A slides a panel out over 280 ms. Product B removes it instantly. Two judges must fail B as a motion defect.
  - A control case has an instant Product A and an animated Product B. Two judges must pass B.
- **No Product A:** a session without `product_a` produces the same outputs as today.
- **Coverage:** `finalize-session` lists every pair with its state.
