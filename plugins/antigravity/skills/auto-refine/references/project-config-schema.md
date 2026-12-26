# Project Configuration Schema (`.auto-refine/config.json`)

Every target workspace uses `.auto-refine/config.json` as its explicit, versioned contract for project identity, design philosophy, build/record/test commands, and auditor settings. Always create or validate it via `autorefine.py session init-config` and `autorefine.py session validate-config`.

## Artifact & Run Directory Convention

Store round recordings, logs, extracted frames, audited PNGs, locked source snapshots (`<session_dir>/source/`), internal session briefs (`<session_dir>/brief.json`), exploration state graphs and embedded edge behaviors (`<session_dir>/exploration_map.json`), and cached official vendor design guidelines (`.auto-refine/guidelines/<platform>-<version>/`) inside the workspace-local `.auto-refine/` directory (gitignored via `.gitignore` in the target project, or kept outside VCS staging). Keeping frames and cached guidelines inside the target repository guarantees that subagents across Antigravity, Claude Code, and Codex can access staged `.png` frames without host-path sandbox rejections, while the parent orchestrator inlines verified cached `.md` guideline content directly into judge prompts.

## Fields

| Field | Required | Type | Description |
| --- | --- | --- | --- |
| `app_name` | Yes | `string` | Application display or package name |
| `platform` | Yes | `string` | Platform and UI toolkit (e.g., `iOS & iPadOS (UIKit)`, `Web (React / Playwright)`) |
| `design_principles` | Yes | `string[]` | Core visual and interaction invariants the agent must protect |
| `ui_test_command` | Yes | `string` | Command template to drive one scenario (`{{SCENARIO_ID}}`, `{{LOG_PATH}}`) |
| `full_test_command` | Yes | `string` | Full regression test gate run before every wave commit |
| `record_command` | Optional | `string \| null` | Separate screen-capture command (`{{VIDEO_PATH}}`); omit or set `null` when `ui_test_command` records video natively (e.g., Playwright) |
| `target_devices` | Optional | `string[]` | Simulator, emulator, device, or viewport targets |
| `hig_standard` | Optional | `string` | External design guideline bar (e.g., `Apple HIG`, `WCAG AA`) |
| `auditor_model` | Optional | `string \| null` | Visual auditor model override (`null` uses host default: Antigravity `pro`, Claude Code `opus`, Codex session model) |
| `auditor_reasoning_effort` | Optional | `string \| null` | Reasoning effort override (`null` uses host default: `high` on Claude Code and Codex; ignored on Antigravity where reasoning tier is part of `auditor_model`) |
| `static_check_command` | Optional | `string` | Repository static invariant gate (e.g., prohibited APIs, i18n/language check, linter) |
| `deploy_command` | Optional | `string \| null` | Physical device or staging smoke deploy command for final wrap-up |
| `ledger_path` | Optional | `string` | Path to persistent playtest ledger (default `"playtest-ledger.md"`, or `"playtest-ledger-<target>.md"` via `--ledger-target <target>`) |

## Example

```json
{
  "app_name": "ExampleApp",
  "platform": "iOS & iPadOS (UIKit)",
  "target_devices": ["iPhone 18 Pro Simulator", "iPad Pro 11-inch Simulator"],
  "hig_standard": "Apple Human Interface Guidelines",
  "design_principles": [
    "Keep primary toolbars anchored during in-place content rotation.",
    "Preserve asymmetric 0.618 primary splits in landscape containers.",
    "Clear notches, dynamic islands, status bars, and home indicators in every modal."
  ],
  "auditor_model": null,
  "auditor_reasoning_effort": null,
  "record_command": "xcrun simctl io $UDID recordVideo --codec=h264 --force {{VIDEO_PATH}}",
  "ui_test_command": "TEST_RUNNER_SCENARIO={{SCENARIO_ID}} xcodebuild test-without-building ... > {{LOG_PATH}} 2>&1",
  "full_test_command": "python3 utils/run-tests.py --full",
  "static_check_command": "python3 utils/run-tests.py --static",
  "deploy_command": null,
  "ledger_path": "playtest-ledger.md"
}
```
