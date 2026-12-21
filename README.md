# Auto Refine (`auto-refine`)

An autonomous prototype-to-native conversion, prototype synchronization, and multi-round visual/interactive UI refinement plugin built from a single source of truth (`core/`) and compiled into three native, lossless plugin bundles for **Antigravity**, **Claude Code**, and **OpenAI Codex**.

## Installation

### Antigravity
```bash
agy plugin install /path/to/auto-refine/plugins/antigravity
```

### Claude Code
```bash
claude plugin marketplace add /path/to/auto-refine
claude plugin install auto-refine@auto-refine
```

### OpenAI Codex
```bash
codex plugin marketplace add /path/to/auto-refine
codex plugin add auto-refine@auto-refine
```

Optional: to also expose `visual-auditor` as a named Codex custom subagent role, copy `plugins/codex/codex-agents/visual-auditor.toml` into `~/.codex/agents/visual-auditor.toml` (global) or `.codex/agents/visual-auditor.toml` (per-repo). Even without that step, the `auto-refine` skill dispatches isolated read-only auditor subagents using `skills/auto-refine/references/visual-auditor-prompt.md`.

## Repository Architecture

Edit only `core/` and regenerate the committed platform bundles via `tools/build_plugins.py`:

- `core/` — Single source of truth:
  - `plugin.meta.json` — Shared identity, version, author, license, keywords, and suggested prompts.
  - `assets/` — Shared square PNG (`icon.png`, 512x512) and vector SVG (`logo.svg`).
  - `scripts/` — Shared Python 3 stdlib scripts (`refine_controller.py`, `session_brief.py`, `interaction_pairs.py`, `pair_audit_jobs.py`, `verify_capture_integrity.py`, `report_product_a.py`, `exploration_map.py`, `build_report.py`, `extract_frames.py`, `prepare_audit_jobs.py`, `record_ios_probe.py`, `record_macos_probe.py`, `archive_wave.py`, `work_queue.py`, `stage_workspace.py`, `serve_reports.py`) plus the workspace-Playwright HTML prototype capture adapter (`product_a_capture/html_capture.mjs`).
  - `references/` — Shared project config schema, prototype-to-app & behavior-driven refinement runbook (`product-a-to-product-b.md`), autonomous exploration path discovery (`exploration-path-discovery.md`), offline Before/After comparison report spec (`comparison-report.md`), continuity probe contract, work-queue guide, macOS VM setup guide, ledger template, and recording pitfalls guide.
  - `prompts/` — Canonical skill workflows (`auto-refine.skill.md`, `preflight.skill.md`, `ui-capture.skill.md`) and auditor rubric (`visual-auditor.body.md`).
  - `adapters/` — Thin platform adapters (`antigravity.json`, `claude-code.json`, `codex.json`).
- `tools/build_plugins.py` — Deterministic generator (`--check` verifies zero drift between `core/` and generated outputs).
- `plugins/antigravity/` — Native Antigravity plugin (`.antigravity-plugin/plugin.json`, `agents/visual-auditor.md` with `model: pro` + `commandExecutionPolicy: sandbox` + `read_file`, and `skills/auto-refine/`).
- `plugins/claude-code/` — Native Claude Code plugin (`.claude-plugin/plugin.json` + `icon.png`, `agents/visual-auditor.md` with `tools: Read`, `disallowedTools: Write, Edit, Bash`, `model: opus`, `effort: high`, and `skills/auto-refine/`).
- `plugins/codex/` — Native OpenAI Codex plugin (`.codex-plugin/plugin.json`, `skills/auto-refine/` with `agents/openai.yaml` and `references/visual-auditor-prompt.md`, plus `codex-agents/visual-auditor.toml` with `sandbox_mode = "read-only"` and `model_reasoning_effort = "high"`).
- `.claude-plugin/marketplace.json` & `.agents/plugins/marketplace.json` — Root marketplace catalogs pointing at `./plugins/claude-code` and `./plugins/codex`.

## Development & Verification

After editing anything under `core/`, rebuild and validate:

```bash
python3 tools/build_plugins.py
python3 tools/build_plugins.py --check
agy plugin validate --strict plugins/antigravity
claude plugin validate --json plugins/claude-code
claude plugin validate --json .claude-plugin/marketplace.json
```
