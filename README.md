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

Optional: to also expose `visual-auditor`, `behavior-observer`, and `behavior-judge` as named Codex custom subagent roles, copy `plugins/codex/codex-agents/*.toml` into `~/.codex/agents/` (global) or `.codex/agents/` (per-repo). Even without that step, the `auto-refine` skill dispatches isolated read-only subagents using `skills/auto-refine/references/{visual-auditor,behavior-observer,behavior-judge}-prompt.md`.

## Repository Architecture

Edit only `core/` and regenerate the committed platform bundles via `tools/build_plugins.py`:

- `core/` — Single source of truth:
  - `plugin.meta.json` — Shared identity, version, author, license, keywords, and suggested prompts.
  - `skill_manifest.json` — Declarative per-skill distribution manifest slicing each skill (`auto-refine`, `preflight`, `ui-capture`) down to only its required CLI scripts, `_autorefine/` subpackages, probes, and reference documents (zero test fixtures shipped in plugins).
  - `assets/` — Shared square PNG (`icon.png`, 512x512) and vector SVG (`logo.svg`).
  - `scripts/` — Seven-line Python 3 stdlib CLI launchers (`refine_controller.py`, `session_brief.py`, `interaction_pairs.py`, `pair_audit_jobs.py`, `verify_capture_integrity.py`, `exploration_map.py`, `build_report.py`, `extract_frames.py`, `prepare_audit_jobs.py`, `record_ios_probe.py`, `record_macos_probe.py`, `build_ios_probe.py`, `build_macos_probe.py`, `archive_wave.py`, `work_queue.py`, `stage_workspace.py`, `serve_reports.py`), the layered `_autorefine/` package (`common`, `ledger`, `capture`, `map`, `session`, `audit`, `report`, `workflows`, `cli`, and static `templates`), and the workspace-Playwright HTML capture adapter (`web_capture/html_capture.mjs`).
  - `references/` — Shared project config schema, prototype-to-app & behavior-driven refinement runbook (`prototype-conversion.md`), autonomous exploration path discovery (`exploration-path-discovery.md`), offline Before/After comparison report spec (`comparison-report.md`), continuity probe contract, work-queue guide, macOS VM setup guide, ledger template, and recording pitfalls guide.
  - `prompts/` — Canonical skill workflows (`auto-refine.skill.md`, `preflight.skill.md`, `ui-capture.skill.md`) and three dedicated read-only subagent definitions (`visual-auditor.body.md`, `behavior-observer.body.md`, `behavior-judge.body.md`).
  - `adapters/` — Thin platform adapters (`antigravity.json`, `claude-code.json`, `codex.json`).
- `tests/` — Domain-organized test suite mirroring `_autorefine/` (`common`, `ledger`, `map`, `session`, `capture`, `audit`, `report`, `workflows`), alongside `web_capture/`, `cli/`, `packaging/`, `architecture/`, `e2e/`, `support/`, and `fixtures/`.
- `tools/build_plugins.py` — Deterministic generator (`--check` verifies zero content or mode-bit drift between `core/` and generated outputs).
- `plugins/antigravity/` — Native Antigravity plugin (`.antigravity-plugin/plugin.json`, `agents/{visual-auditor,behavior-observer,behavior-judge}.md`, and `skills/{auto-refine,preflight,ui-capture}/`).
- `plugins/claude-code/` — Native Claude Code plugin (`.claude-plugin/plugin.json` + `icon.png`, `agents/{visual-auditor,behavior-observer,behavior-judge}.md`, and `skills/{auto-refine,preflight,ui-capture}/`).
- `plugins/codex/` — Native OpenAI Codex plugin (`.codex-plugin/plugin.json`, `skills/{auto-refine,preflight,ui-capture}/`, and `codex-agents/{visual-auditor,behavior-observer,behavior-judge}.toml`).
- `.claude-plugin/marketplace.json` & `.agents/plugins/marketplace.json` — Root marketplace catalogs pointing at `./plugins/claude-code` and `./plugins/codex`.

## Development & Verification

After editing anything under `core/`, rebuild, run the test suite, and validate:

```bash
python3 tools/build_plugins.py
python3 tools/build_plugins.py --check
python3 -m unittest discover -s tests -t . -v
agy plugin validate --strict plugins/antigravity
claude plugin validate --json plugins/claude-code
claude plugin validate --json .claude-plugin/marketplace.json
```
