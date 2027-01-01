<p align="center">
  <img src="core/assets/logo.svg" alt="Auto Refine logo" width="80" height="80">
</p>

<h1 align="center">Auto Refine</h1>

<p align="center">
  Auto Refine builds apps for iOS, iPadOS and macOS from HTML prototypes and syncs edits while preserving intentional fixes. Its frame-by-frame reviews also support web apps and include an offline diff viewer and exploration map.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Hosts-Antigravity%20%C2%B7%20Codex%20%C2%B7%20Claude%20Code%20%C2%B7%20Pi-0F172A?labelColor=1E293B&color=0284C7" alt="Hosts: Antigravity, Codex, Claude Code, Pi">
  <img src="https://img.shields.io/badge/License-Apache_2.0--NC-0F172A?labelColor=1E293B&color=0284C7" alt="License: Apache 2.0-NC">
</p>

## The Refinement Loop

The **source** is the prototype or app Auto Refine explores to discover behaviors. The **destination** is the product it builds, syncs or refines. When you refine an existing app against itself, that app fills both roles.

Auto Refine gathers source metadata once. Each iteration prepares a runnable baseline and uses **UI Capture** to [discover behaviors](core/references/behavior-discovery.md) and extend the exploration map. The coordinator [assigns journeys](core/references/behavior-discovery.md#9-dispatch-and-integration) to small tasks, integrates the results and uses **UI Capture** again on the integrated build. Independent observers and judges evaluate every step. One passing build across all journeys earns one round.

**Use separate worktrees for simultaneous edits and take turns in a shared worktree.** This applies to the user, the coordinator and the agents making changes. The coordinator can reuse a checkout handed over by the user. Independent writers each get a linked Git worktree. Reviewers need none. The [task registry](core/references/behavior-discovery.md#assign-a-checkout-before-editing) enforces one live editing claim per checkout.

```mermaid
flowchart TD
  setup["Preflight and source metadata · once"] --> check{"Check budget and resume work"}
  check -- "New iteration" --> prep["Prepare the baseline"]
  prep --> discover["Discover Behaviors · UI Capture"]
  discover --> map["Extend and validate journeys"]
  map --> dispatch["Assign journeys to tasks"]
  dispatch --> worktrees{"Separate worktrees available?"}
  worktrees -- "Yes" --> implement["Edit in parallel, one writer per worktree"]
  worktrees -- "No" --> serial["Take turns in the destination checkout"]
  implement --> build["Integrate and build once"]
  serial --> build
  build --> capture["Observe Build Results · UI Capture"]
  capture --> audit{"Blind observation and independent judgments"}
  audit -- "Invalid evidence" --> capture
  audit -- "Defect" --> fix["Assign affected journeys for repair"] --> worktrees
  audit -- "All journeys pass" --> report["Automatic milestone, report and checkpoint"]
  report --> check
  check -- "Goal or cutoff" --> done["Finalize and preserve unfinished work"]
```

## Diff Viewer & Exploration Map

Every wave updates a self-contained HTML report and a Markdown summary so you can inspect every visual change and navigate every discovered screen without digging through logs or re-running the app.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/report-preview-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="assets/report-preview-light.png">
  <img alt="Auto Refine report showing the Before/After Wipe Slider, Δ1 issue callout, behavior checklist, and Picture-in-Picture Exploration Map" src="assets/report-preview-light.png">
</picture>

- **Interactive Before/After comparator:** Inspect every fix with a Wipe Slider, Pixel Diff overlay, or Side-by-Side view, complete with numbered callouts (`Δ1`, `Δ2`) highlighting the exact region that changed.
- **Picture-in-Picture Exploration Map:** Navigate every discovered screen and flow from a single root graph, filter by round, path, or issue severity, and play back motion clips for transition fixes.
- **Behavior completion checklist:** Compare source and destination observations for each behavior, check the two judges' verdicts and review destination improvements you could bring back to the source.

## Workflows

State your goal in plain language. Auto Refine detects whether you are building from a wireframe, syncing recent edits, or polishing an existing app.

Auto Refine explores the live source and reads existing UI tests for launch options, fixtures and paths through the interface. The `ui-capture` skill can reuse a test that delivers real input or reproduce its setup and exercise the action with a driver. Auto Refine records the visible response and investigates differences from test expectations.

| Workflow | Example Prompt | What Auto Refine Does |
| --- | --- | --- |
| **Build from a prototype** | *"I have an HTML wireframe. Build a macOS app based on this and refine it."* | Locks an immutable copy of your wireframe, retrieves the target OS version's official vendor design guidelines, observes every prototype interaction, builds the app, and refines it until every observed behavior passes blind verification. |
| **Sync prototype edits** | *"I changed the wireframe. Bring the app up to date without losing app fixes."* | Fingerprints each scenario against the previous session, carries unchanged verdicts forward, reopens only edited or added behaviors, preserves recorded fixes in the destination, and suggests improvements for the source. |
| **Refine an existing app** | *"Run 20 rounds of autonomous visual QA refinement across my app."* | Maps reachable screens autonomously, runs interaction tests with real input, audits frame-by-frame visual quality and motion continuity, fixes confirmed defects, and checkpoints waves with full regression tests. |

## Guarantees

- **Real-input interaction only:** Interactive tests drive the target through real input paths (such as hardware pointer and keyboard events on macOS, XCUITest touch and gesture synthesis on iOS and iPadOS, or Playwright browser events on web apps) rather than accessibility shortcuts.
- **Synchronized continuity capture.** For apps built for iOS, iPadOS or macOS, the continuity probe runs inside the app and logs input, animation and drawing intervals alongside recorded video. Auto Refine verifies the app's identity before using those intervals.
- **Blind review.** A fresh observer describes the destination from ordered frames. Two independent judges check interaction, appearance and motion against the user's requirements. For build and sync work, they also evaluate each required source behavior and explain adaptations for the platform and product stage.
- **Fail-closed verification gates:** Sessions stop cleanly when a target lacks a real-input driver or synchronized recorder, when recorded frames go stale, or when a wall-clock deadline arrives before every observed behavior is implemented.

## Stop Conditions

| Mode | When the Session Wraps Up | Example Phrase |
| --- | --- | --- |
| **Fixed rounds** | Wraps up after completing at least `N` passing rounds, and in prototype-conversion sessions, after every observed behavior is implemented. | *"Run 20 refinement rounds."* |
| **Wall-clock deadline** | Wraps up before a specified local clock time and timezone, reserving a wrap-up buffer for final tests and report generation. | *"Keep refining until 07:00 Asia/Shanghai."* |
| **Hybrid** | Completes at least `N` rounds and all observed behaviors, or continues refining until the wall-clock cutoff arrives. | *"Run at least 10 rounds and keep going until 08:00."* |

> [!NOTE]
> You can extend an active session at any time by asking for extra hours or additional rounds without losing recorded waves, exploration paths, or verified behavior verdicts.

## Installation

### Antigravity

```bash
agy plugin install https://github.com/WeZZard/auto-refine/tree/main/plugins/antigravity
```

### OpenAI Codex

```bash
codex plugin marketplace add WeZZard/auto-refine
codex plugin add auto-refine@auto-refine
```

### Claude Code

```bash
claude plugin marketplace add WeZZard/auto-refine
claude plugin install auto-refine@auto-refine
```

### Pi

```bash
pi install git:github.com/WeZZard/auto-refine
```

For a local checkout, run `pi install "$PWD/plugins/pi"` from the repository root instead. Start Pi in your project or run `/reload` in an open session. The [Pi package](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/packages.md) provides three [skill commands](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/skills.md), `/skill:auto-refine`, `/skill:preflight` and `/skill:ui-capture`.

```text
/skill:auto-refine Refine the search experience in my macOS app for 5 rounds.
```

## Prerequisites & Built-In Capture Drivers

Auto Refine requires **Python 3.15** (`python3`, pinned in `.python-version`) and `ffmpeg` on the host machine. Choose the driver for the app's target platform. Web apps and HTML prototypes use the browser driver.

| Built-In Driver | Input & Capture Path | Prerequisites |
| --- | --- | --- |
| **macOS** | Hardware pointer and keyboard events with ScreenCaptureKit recording and AppKit continuity probe. | Xcode command-line tools, `cua-driver` or an isolated macOS VM worker, and Screen Recording permission. |
| **iOS and iPadOS** | XCUITest touch, gesture, and simulator controls with synchronized Simulator video and UIKit continuity probe. | Xcode and iOS Simulator runtime. |
| **Web apps and HTML prototypes** | Live browser input for gestures and delayed responses. A bundled helper can inventory controls, replay clicks and key presses, and sample finite Web Animations. | Node.js and Playwright with Chromium. Web app runs also require synchronized video capture. |

When using a [continuity probe](core/references/continuity-probe.md), pass the selected build's bundle ID to `record-case` with `--app-bundle-id`. For iOS and iPadOS, use XCUITest or launch the app directly in Simulator. For macOS, launch the app directly or through a driver. Rebuild older probes and recapture if the log lacks the app identity.

## License

Licensed under the [Apache 2.0-NC License](LICENSE) (`LicenseRef-Apache-2.0-NC`).
