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

## Standing Defaults

1. Edit only `core/`, then regenerate `plugins/` with `tools/build_plugins.py`.
   - Source: the repository README ("Edit only `core/` and regenerate the
     committed platform bundles").
2. The skill suggests system configuration changes to the user and never runs
   them itself. See decision 1.
