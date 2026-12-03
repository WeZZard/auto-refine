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

## Standing Defaults

1. Edit only `core/`, then regenerate `plugins/` with `tools/build_plugins.py`.
   - Source: the repository README ("Edit only `core/` and regenerate the
     committed platform bundles").
2. The skill suggests system configuration changes to the user and never runs
   them itself. See decision 1.
