# Index of User Stories

## Table of Contents

Report Reviewer
VM Maintainer

## Report Reviewer

1. US-30: Show single-frame or diff-gated Entrance Overview instead of Whole-Path Overview.
2. US-31: Move Exploration Steps to a rightmost desktop panel with narrow-viewport auto-collapse and step highlighting.
3. US-32: Add an Exploration Steps menu button to the mobile topbar next to Session Overview and theme toggle.
4. US-33: Bound desktop screenshot and video sizes by physical device dimensions and remaining stage space.
5. US-34: Provide one-time per-display 1:1 physical size calibration saved in browser storage.
6. US-35: View a single-rooted Exploration Map anchored at `root_screen`, with dashed `direct_entry` bridges for non-root launches, auto-omitted once solid paths reach `entry_screen`, and cycle through all paths referencing a shared screen node.
7. US-36: View each path's `Entrance Overview` for its `focus_screen` while preserving strict single-root `entry_screen` topology.
8. US-37: Review a cohesive bullet-point `What Changed` summary in Change-First, Condition-After order with collapsible `Implementation Details` and semantic-only bottom callout chips.
9. US-38: Navigate the mobile Exploration Map with native map/photo gestures and a report-aligned docked screen inspector sheet.
10. US-40: Browse all historical AutoRefine Sessions on the Report DevServer homepage (`RG-6`) with round counts and open any Session's Comparison Report via click or keyboard arrows.
11. US-41: Focus on each Round's isolated refinements inside a Session's Comparison Report (`By Round` in `RG-1`, defaulting to `Refined` with an `All` toggle) over a shared Exploration Map, and step across items with `Up` and `Down` arrow keys.

## VM Maintainer

1. US-15: Single-VM-to-cluster migration isolation and multi-node sync verification.
2. US-16: Multi-node image sync monitoring, staleness alerts, and synced-host lease filtering.
3. US-39: Compact, lossless cross-platform `SKILL.md` bundles with reference offload, controller session helpers, and strict 24 KB build-time enforcement.
4. US-42: Serialize local test-time workloads through a machine-local test-time queue and serialize branch landings through per-target merge queues.
5. US-43: Offload macOS, iOS, and iPadOS test-time workloads to capability-matched external workers with whole-host exclusive isolation and automatic local-queue fallback.
