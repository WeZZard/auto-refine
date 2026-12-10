# Intents

The user's goals, taste and standing defaults for `auto-refine`. This page
overrides `docs/decisions.md`.

## Goals

1. End-user experience of the macOS recorder setup comes first.
   - The user's words (2026-12-02): "I like to make it more optimized to optimize
     the end-user experience."
2. The skill helps the user avoid the macOS 30-day Screen Recording re-prompt
   by suggesting configuration the user runs (see decision 1).
   - The user's words (2026-12-02): "I like to make the skill able to
     automatically help set up some configurations to help the user build a
     better user experience, just to suppress that 30-day reprompt experience."
3. The offline comparison report renders captured screens and clips within
   natural physical device bounds and available stage space, shows scene
   context via Entrance Overview without meaningless static comparisons, and
   places Exploration Steps in a right-hand desktop panel and a mobile topbar
   drawer so Fixed Issues remain prominent.
   - The user's words (2026-12-03): "Whole Path Overview is not scientific
     because it is not a static-point comparison... So Whole Path Overview is
     unnecessary; only fixed issues are needed. If you want an overview, it
     should only have one frame showing what the scene looks like, or compare if
     the entrance itself improved... match physical device size on desktop
     while constrained by the display size and remaining space after left and
     right columns... place Exploration Steps on the rightmost panel on
     desktop, and add a menu button to the right of Session Overview and theme
     toggle on mobile to open Exploration Steps."
4. The Exploration Map is strictly single-rooted at one declared launch screen
   (`root_screen`), reuses canonical screen nodes across test variants and
   conditions, and connects non-root test launches via dashed `direct_entry`
   edges from `root_screen` until solid steps reach them (see decisions 18 and 19).
   - The user's words (2026-12-03): "In principle it should be a single-rooted
     graph, because our app has only one launch screen." / "Overall, the effect I
     want is single-rooted. However, sometimes our test does not start from this
     root scene... it can be expressed with a dashed line in between." / "Accept
     this recommendation."
5. Defect comparison cards replace disconnected `Before` / `After` text dumps
   with a bullet-point `What Changed` summary written in simple, plain,
   grammatically complete sentences using standard terminology in Change-First,
   Condition-After clause order, fold code details into `Implementation Details`,
   and hide unlabelled `Pixel diff #N` chips beneath media (see decision 20).
   - The user's words (2026-12-04): "The note should be the description of the
     modification, right?" / "It must use bullet points, and the description
     must be concise, grammatically complete, use standard terminology. Simple
     and plain language." / "The first clause states what actually changed, and
     the condition comes afterward." / "OK, go ahead with this design. I prefer
     Option 1."
6. On mobile, the Exploration Map feels like a native map and photo canvas
   (in-map single-tap screen inspector sheet, failure-dependency
   `require(toFail:)` single-tap vs. double-tap disambiguation, double-tap node
   focus/reset and canvas zoom/reset, one-thumb double-tap-drag zoom, and
   interruptible inertial panning) while matching the report page's quiet
   stone/zinc visual craft and isolating browser visual-viewport zoom so
   double-tapping zooms only the map canvas content without scaling the outer
   map navigation bar (see decisions 21, 22, and 23).
   - The user's words (2026-12-04): "Model the mobile exploration map
     experience after Photos, Google Maps, or Apple Maps." / "I think the
     interaction design is great, go ahead with this... match the original
     report page's UI design style." / "When I first enter and the whole page
     zoom is 1.0, double tapping should only zoom the map content itself, not
     the outer map navigation bar." / "If you want to handle the conflict
     resolution between double tap and single tap, you need to delay the
     trigger time of the single tap and use the max duration of the double tap
     as the delayed time of the single tap." / "Yep, go on."
7. Outer AutoRefine skill invocations (`Sessions`) are split cleanly from inner
   refinement iterations (`Rounds`): all rounds within one skill invocation
   share a single `exploration_map.json` and `Exploration Map`, the Report
   DevServer homepage (`/`) lists all historical skill invocations leading into
   each invocation's Comparison Report page, and the Comparison Report provides
   a `By Round` mode (defaulting to refined rounds with an `All` toggle) plus
   `Up` and `Down` arrow-key navigation across isolated per-round results (see
   decisions 27, 28, and 29).
   - The user's words (2026-12-05): "This plugin implements `run`, meaning each
     invocation of the AutoRefine skill, not the iterations or, say, rounds
     inside each AutoRefine task. We need to split them up. We need to build the
     following add-ons: - For each AutoRefine skill invocation, the rounds just
     explore the app from the same baseline. Then we can just think the
     exploration map is roughly stable. We refine. We didn't remove functions
     and we didn't add functions so they can share the same exploration map. -
     We have to build the following navigations: when we come to the report
     DevServer homepage, we should see a list of all the historical other
     AutoRefine skill invocations. By clicking any one of these invocations, we
     just enter the same page, which is just the refine compare page. Inside
     that page we should have an opportunity to select to focus on what each run
     has refined. This should also consider keyboard navigation. We can just
     navigate between the isolated results for each iteration, each run, with
     keyboard up and down arrows. That's it. Currently the exploration map just
     shows the explorations of each round and I think that is okay." / "I'll
     take your recommendations"
8. AutoRefine discovers external execution capabilities openly at prompt time
   against a `capabilities` plus whole-host `isolation: "exclusive"` contract
   (without hardcoding a specific external provider in Python scripts),
   offloads full `macos`, `ios`, and `ipados` test-time workloads to verified
   exclusive external workers so they bypass the local test queue, waits
   non-blockingly on `CAPACITY_BUSY`, falls back immediately to a built-in
   machine-local FIFO `test` queue whenever external resource exclusivity is
   absent or unguaranteed, and serializes branch landings through per-target
   merge queues (see decisions 30, 31, 32, and 33).
   - The user's words (2026-12-06): "I deployed three AutoRefine tasks: - Focus
     on a Mac OS app - Focus on an iPhone app - Focus on an iPad app. These
     three tests are running on the same machine. During the tests there are
     some animation tests that are very sensitive to CPU usage... The animation
     tasks failed but there were false negatives." / "Go with this design."
   - The user's words (2026-12-06, translated from Chinese): "AutoRefine should
     not assume it executes tasks on a single machine; instead, it should
     discover external capabilities and relay test tasks to external systems...
     Refer to MCP Relay's latest capabilities design, and when discovering
     external capabilities, if an external capability cannot guarantee resource
     isolation, we run on the local machine instead."

9. A session can build Product B from Product A plus the owner's instructions,
   and its judges judge Product B against what the instructions inject.
   - The user's words (2026-12-10): "My thesis is that the other refine skill
     could be reframed into a product: A plus instructions, then come to
     product B. The product here just means the product, not something that we
     sell in the market, just something produced by other people or AI." /
     "We just have those evaluators, those checkers, those judges to help us
     judge the quality of this app. Previously we judged for difference but
     currently we just inject what to judge into the process of judgment."

## Standing Defaults

1. Edit only `core/`, then regenerate `plugins/` with `tools/build_plugins.py`.
   - Source: the repository README ("Edit only `core/` and regenerate the
     committed platform bundles").
2. The skill suggests system configuration changes to the user and never runs
   them itself. See decision 1.
3. Keep rendered `SKILL.md` bodies within the `24,000`-byte strict
   cross-platform ceiling (enforced by `tools/build_plugins.py`) by placing
   detailed runbooks in `core/references/` and deterministic multi-step
   orchestration in `core/scripts/` while preserving full operational
   semantics (see decisions 25 and 26).
4. Capture drives the target with simulated hardware pointer and key
   events, never accessibility actions, except for typing text. A capture
   that cannot deliver hardware events fails instead of falling back.
   - The user's words (2026-12-10): "I think I have enforced that the UI
     capture process should always click with real mouse events. It should
     send with real keyboard events, real hardware events, instead of
     accessibility events, unless for keyboard typing." / "That skill should
     just enforce simulated hardware events, not accessibility events, and I
     think that can solve the problem."
   - Device controls count as real input. The user's words (2026-12-10): "I
     can find: shake, action button, app switcher, Siri, rotate left, rotate
     right, screenshot, record screen, even lock and home on the controls menu
     of the Device Hub. ... So even that cannot be simulated with the test
     cases, the programmatic test cases, but it can just be performed by the
     agent, right?"
