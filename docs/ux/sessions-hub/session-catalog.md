# UX-7: Report DevServer Sessions Hub and Session Catalog List (`RG-6`)

## Homepage Layout (`GET /`)

```text
+-----------------------------------------------------------------------+
| AUTO REFINE · SESSIONS                                                |
| <AppName> Sessions                      [ Latest Session -> ] [Theme] |
| N sessions · M total rounds · <Platform>                              |
+-----------------------------------------------------------------------+
| [ Filter by session ID, app, or platform...            ]   N sessions |
+-----------------------------------------------------------------------+
| * 2026-12-05 07:00 -08:00 [LATEST] [6 rounds · 4 refined] 4/4 · 5/5 ->| <- RG-6
|   overnight-polish-reader-ios-... · iOS · 3 static, 2 motion · 6 scr  |
|   =================================================================== |
| * 2026-12-03 21:30 -08:00          [2 rounds · 2 refined] 3/3 · 2/2 ->|
|   toolbar-audit-reader-ios-... · iOS · 2 static, 0 motion · 5 scr     |
|   =================================================================== |
+-----------------------------------------------------------------------+
```

- The Report DevServer homepage (`GET /`) presents each AutoRefine skill invocation as a `Session` rather than an undifferentiated `Run`:
  - The top kicker reads `Auto Refine · Sessions`.
  - The page heading reads `<AppName> Sessions` (or `<Project> Sessions` when no single application name dominates).
  - The primary header button reads `Latest Session →` and links to `/latest`.
  - Hero metadata and `#run-count` report `1 session` or `N sessions`, appending total round count across discovered sessions whenever `rounds_total > 0`.
- Each entry in `Session Catalog List` (`RG-6`, rendered inside `#runs-list` as `.run-row` anchors) displays:
  - Status dot, formatted timestamp (or `app_name` when multiple apps share `--runs-root`), `Latest` tag on the newest session, and a tabular round summary tag (`<rounds_total> rounds · <rounds_refined> refined` when `rounds_refined > 0`, or `<rounds_total> round` / `<rounds_total> rounds` when zero rounds recorded fixes) whenever `rounds_total > 0`.
  - Right-aligned path and defect completion metrics (`<paths_passed>/<paths_total> paths · <defects_fixed>/<defects_total> fixed →`) and progress bar.
  - Clicking any row navigates directly into that Session's Comparison Report page (`/runs/<folder_id>/`, with `/sessions/<folder_id>/` also supported as an HTTP route alias).

## Keyboard Navigation on Homepage (`RG-6`)

- Pressing `ArrowDown` or `ArrowUp` (without `Meta`, `Ctrl`, or `Alt` modifiers, and outside `<textarea>` or `<select>`) moves `.keyboard-selected` highlight across visible `.run-row:not(.hidden)` items, starting at index `0` on the first `ArrowDown` even when `#run-filter` has focus so reviewers can filter and immediately step down into results.
- Pressing `Enter` while a `.run-row.keyboard-selected` row is highlighted navigates directly to that Session's Comparison Report URL.
