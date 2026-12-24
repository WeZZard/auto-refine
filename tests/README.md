# Test Suite

Run the entire test suite from the repository root with standard-library `unittest`:

```bash
python3 -m unittest discover -s tests -t . -v
```

Run a single domain folder when iterating on one subsystem:

```bash
python3 -m unittest discover -s tests/ledger -t . -v
```

## Directory Layout

- `support/` provides shared path constants, handle-safe file utilities, `ffmpeg` media generators, subprocess runners, and `SessionBuilder` without defining any test cases.
- `fixtures/html/` stores the HTML and JSON prototype fixtures used by the browser capture tests.
- `common/` contains in-process unit tests for `_autorefine.primitives` covering slugs, image validation, and file-system boundary checks.
- `ledger/` contains in-process unit tests for `_autorefine.ledgers` covering plain-language behavior validation and the behavior/defect ledgers.
- `map/` contains in-process unit tests for `_autorefine.exploration_map` covering single-root state graphs, capture slots, and status guards.
- `session/` contains in-process unit tests for `_autorefine.session` covering source locking, session briefs, vendor guidelines, runtime capability checks, lifecycle rollbacks, baselines, and pacing.
- `capture/` contains in-process unit tests for `_autorefine.capture`, `_autorefine.slicer`, and `_autorefine.work_queue` covering input event integrity, slicer contracts, work-queue store invariants, and iOS continuity probe keyboard instrumentation.
- `audit/` contains in-process unit tests for `_autorefine.audit` covering paired job planning, blind observer isolation, prompt fencing, and two-judge reconciliation.
- `report/` contains in-process unit tests for `_autorefine.report` covering atomic generation publication, completion status alignment, raw instruction privacy, source reference cards, and Markdown escaping.
- `workflows/` contains in-process unit tests for session finalization (`_autorefine.report.finalize_session`).
- `refactoring/` verifies cross-process, `ffmpeg`, probe preflight, workspace staging, and live HTTP Byte-Range report hub contracts.
- `web_capture/` runs `core/scripts/web_capture/html_capture.mjs` through Node and Playwright to verify session-lock enforcement, path traversal safety, transition frame capture, control inventory, and live HTML fixtures.
- `cli/` verifies process exit codes, `--help` flags, and JSON standard-output contracts across the unified `core/scripts/autorefine.py` CLI (`session`, `behaviors`, `defects`, `exploration-map`, `capture`, `audit`, `report`, `work-queue`).
- `packaging/` verifies generated plugin bundles under `plugins/` covering manifest-driven flat module slicing, executable file modes, runtime-assembled evaluator prompts, adapter runtime bindings, standalone packaged `autorefine.py` runs, and zero generator drift.
- `architecture/` enforces static rules across the source tree covering flat `_autorefine` module dependency ranks, single unified `autorefine.py` entrypoint with lazy subcommand dispatch, explicit public module signatures, the pinned Python 3.15 runtime (`.python-version`), behavior-descriptive test names, and subprocess/ffmpeg-free domain unit tests.
- `e2e/` exercises complete multi-step command-line workflows covering refine-only sessions, prototype-to-app conversion with re-sync, and capture integrity enforcement.
