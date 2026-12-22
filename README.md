<p align="center">
  <img src="core/assets/logo.svg" alt="Auto Refine logo" width="80" height="80">
</p>

<h1 align="center">Auto Refine</h1>

<p align="center">
  An agent skill plugin that turns HTML prototypes into native apps, syncs prototype edits without losing app-only fixes, and runs autonomous frame-by-frame visual QA backed by an offline diff viewer and exploration map.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Hosts-Antigravity%20%C2%B7%20Codex%20%C2%B7%20Claude%20Code-0F172A?labelColor=1E293B&color=0284C7" alt="Hosts: Antigravity, Codex, Claude Code">
  <img src="https://img.shields.io/badge/License-Apache_2.0--NC-0F172A?labelColor=1E293B&color=0284C7" alt="License: Apache 2.0-NC">
</p>

## The Refinement Loop

Auto Refine discovers reachable screens and paths, drives your app with real input, inspects the recorded frames through blind read-only subagents, fixes confirmed defects, and refreshes the comparison report on every pass until your goal or deadline is reached.

```mermaid
flowchart LR
  map["Map<br/>Discover screens &amp; paths"]
  record["Record<br/>Real input + video"]
  audit["Audit<br/>Blind frame review"]
  fix["Fix<br/>Patch &amp; verify"]
  report["Report<br/>Diffs &amp; app map"]

  map --> record --> audit --> fix --> report
  report -. "Repeat until done" .-> map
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
- **Behavior completion checklist:** Track every observed prototype behavior, its two-judge verification status, and any app-only improvements queued for back-porting to your wireframe.

## Workflows

State your goal in plain language. Auto Refine detects whether you are building from a wireframe, syncing recent edits, or polishing an existing app.

| Workflow | Example Prompt | What Auto Refine Does |
| --- | --- | --- |
| **Build from a prototype** | *"I have an HTML wireframe. Build a macOS app based on this and refine it."* | Locks an immutable copy of your wireframe, retrieves the target OS version's official vendor design guidelines, observes every prototype interaction, builds the app, and refines it until every observed behavior passes blind verification. |
| **Sync prototype edits** | *"I changed the wireframe. Bring the app up to date without losing app fixes."* | Fingerprints each scenario against the previous session, carries unchanged verdicts forward, reopens only edited or added behaviors, preserves recorded app-only fixes, and outputs a back-port list. |
| **Refine an existing app** | *"Run 20 rounds of autonomous visual QA refinement across my app."* | Maps reachable screens autonomously, runs real-input playtests, audits frame-by-frame visual quality and motion continuity, fixes confirmed defects, and checkpoints waves with full regression tests. |

## Guarantees

- **Real-input interaction only:** Interactive tests drive the target through real input paths (such as hardware pointer and keyboard events on macOS, XCUITest touch and gesture synthesis on iOS and iPadOS, or Playwright browser events on web apps) rather than accessibility shortcuts.
- **Synchronized continuity capture:** Native runtime probes log input, animation, and drawing intervals alongside recorded video so frame slicing focuses on real transitions instead of fixed wall-clock polling.
- **Blind, read-only visual auditing:** Three isolated read-only subagents (`visual-auditor`, `behavior-observer`, and `behavior-judge`) inspect recorded frames from disk without seeing the app's source code, and paired behaviors require two-judge agreement.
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

> [!TIP]
> On OpenAI Codex, you can optionally copy `plugins/codex/codex-agents/*.toml` into `~/.codex/agents/` or `.codex/agents/` to register `visual-auditor`, `behavior-observer`, and `behavior-judge` as named custom subagent roles. Without that step, the skill still dispatches isolated read-only subagents using its bundled reference prompts.

### Claude Code

```bash
claude plugin marketplace add WeZZard/auto-refine
claude plugin install auto-refine@auto-refine
```

## Prerequisites & Built-In Capture Drivers

Auto Refine requires `python3` and `ffmpeg` on the host machine and works with any target platform that provides a real-input driver and synchronized video capture. Built-in probes and capture adapters are included for the targets below:

| Built-In Driver | Input & Capture Path | Prerequisites |
| --- | --- | --- |
| **macOS** | Hardware pointer and keyboard events with ScreenCaptureKit recording and AppKit continuity probe. | Xcode command-line tools, `cua-driver` or an isolated macOS VM worker, and Screen Recording permission. |
| **iOS and iPadOS** | XCUITest touch, gesture, and simulator controls with synchronized Simulator video and UIKit continuity probe. | Xcode and iOS Simulator runtime. |
| **Web and HTML prototypes** | Playwright pointer and keyboard events with Web Animations stepping and DOM inventory capture. | Node.js and Playwright with Chromium. |

## License

Licensed under the [Apache 2.0-NC License](LICENSE) (`LicenseRef-Apache-2.0-NC`).
