# UX-6: Defect Comparison Card Narrative and Implementation Details

## Visual Hierarchy Beneath Media Comparisons

```mermaid
flowchart TD
    M["Before / After Media Stage (Wipe, Side-by-Side, or Motion Clip)"] --> A["Semantic AI Audit Callout Chips (.ann-legend, omitted when diff-only)"]
    A --> W["What Changed Block (.what-changed-block > ul.what-changed-list)"]
    W --> I["Collapsed Implementation Details (<details class='impl-details'>)"]
```

- **Media Carries Before-and-After Comparison**: Screenshots and stitched motion clips show the visual Before and After states side by side or via the interactive wipe slider, while the copy directly underneath focuses exclusively on explaining what changed visually.
- **Semantic-Only Bottom Callout Chips (`.ann-legend`)**: `renderAnnotationLegendHtml(annotations)` renders clickable bottom callout chips only for annotations whose `source !== 'diff'` (`AI Audit` callouts). When all annotations on a defect are automatic pixel-diff boxes (`source === 'diff'`), the bottom `.ann-legend` row is omitted completely while the top `.compare-toolbar` `Pixel Diff` toggle button and on-media dashed bounding boxes remain fully functional.

## `What Changed` Bullet Standard

- **Unified Narrative Block (`.what-changed-block`)**: For `status == "fixed"` defects, render a left-accented `.what-changed-block` titled `What Changed` containing a bulleted list (`<ul class="what-changed-list">`) of every bullet in `defect.what_changed`. For non-fixed defects (`open`, `fail`, `deferred`) that do not yet have `what_changed` entries, render `.what-changed-block` titled `Observed Issue` displaying the cleaned `before.note` symptom.
- **Change-First, Condition-After Clause Order**: Every `what_changed` bullet MUST open directly with the UI element and the concrete visual change (`[UI Element + Concrete Visual Change]`), followed by the resolved visual outcome and any triggering condition (`[Resolved Outcome + at/when/in Condition]`). Bullets MUST NOT open with condition-first or past-background clauses such as `"At ..."`, `"When ..."`, `"In Landscape..."`, `"Under ..."`, or `"Previously..."`.
- **Plain Language and Complete Sentences**: Every `what_changed` bullet MUST be a concise, grammatically complete sentence ending with terminal punctuation (`.`, `!`, or `?`) written in simple, plain language with standard UI terminology (`Accessibility Large`, `capsule button`, `bottom sheet`, `gradient fade mask`, `page indicator dots`). Human-facing defect fields (`title`, `what_changed`, `before.note`, `after.note`) MUST NOT include test-runner log tokens (`Verified PASS`, `run-N`, `frame_NNNNN.png`) or raw unexpanded platform enum identifiers (`UICTContentSizeCategory*`, `AccessibilityL`).
- **Clean Legacy Fallback**: For historical `fixed` records lacking `what_changed`, derive clean fallback bullets from `after.note` (or `before.note` when `after.note` is empty) while stripping leading `Verified PASS in run-N frame_N:` log prefixes and humanizing raw `AccessibilityM/L/XL/XXL/XXXL` tokens at presentation time.

## Collapsible Implementation Details Disclosure

- **Single Collapsed Disclosure (`<details class="impl-details changed-files">`)**: Group `Technical Change` (`defect.fix_summary`) and `Changed Files` (`defect.changed_files`) inside one disclosure element that is closed by default (`open == false`) so source-code identifiers, layout constants, and file paths stay out of the primary visual review flow until requested.
- **Summary Header and Omission Rule**: Display `Implementation Details` in `<summary>` (appending `· N file` or `· N files` when `changed_files` is non-empty), and omit the `<details>` element completely when both `fix_summary` and `changed_files` are empty.
