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
- `common/` contains in-process unit tests for `_autorefine.primitives` covering slugs, image validation, fork-safe file locking, and file-system boundary checks.
- `ledger/` contains in-process unit tests for `_autorefine.ledgers` covering plain-language behavior validation and the behavior/defect ledgers.
- `map/` contains in-process unit tests for `_autorefine.exploration_map` covering single-root state graphs, embedded edge behaviors, capture slots, and status guards.
- `session/` contains in-process unit tests for `_autorefine.session` covering source locking, session briefs, vendor guidelines, runtime capability checks, lifecycle rollbacks, baselines, and pacing.
- `capture/` contains in-process unit tests for `_autorefine.capture` and `_autorefine.slicer` covering input event integrity, slicer contracts, and iOS continuity probe keyboard instrumentation.
- `work_queue/` contains unit and process-level boundary tests for `_autorefine.work_queue` covering SQLite WAL `QueueStore`, kernel `flock` `WorkerLease`, FIFO execution with background descendants, running-item cancellation, timeouts, and `SIGKILL` recovery.
- `audit/` contains in-process unit tests for `_autorefine.audit` covering review planning, observer isolation, prompt fencing, quality checks, source fidelity and two-judge reconciliation.
- `report/` contains in-process unit tests for `_autorefine.report` covering atomic generation publication, completion status alignment, raw instruction privacy, source reference cards, and Markdown escaping.
- `workflows/` contains in-process unit tests for session finalization (`_autorefine.report.finalize_session`).
- `refactoring/` verifies cross-process, `ffmpeg`, probe preflight, workspace staging, and live HTTP Byte-Range report hub contracts.
- `web_capture/` runs `core/scripts/web_capture/html_capture.mjs` through Node and Playwright to verify session-lock enforcement, path traversal safety, transition frame capture, control inventory, and live HTML fixtures.
- `cli/` verifies process exit codes, `--help` flags, and JSON standard-output contracts across the unified `core/scripts/autorefine.py` CLI (`session`, `defects`, `exploration-map`, `capture`, `audit`, `report`, `work-queue`).
- `packaging/` verifies that all hosts share the same reviewer requirements, clarification guidance, role prompts and evidence revisions. It also checks module selection, file modes, standalone packaged `autorefine.py` runs and generator drift. When the Pi CLI is installed, it checks skill discovery in an isolated, offline profile.
- `architecture/` enforces static rules across the source tree covering flat `_autorefine` module dependency ranks, single unified `autorefine.py` entrypoint with lazy subcommand dispatch, explicit public module signatures, the pinned Python 3.15 runtime (`.python-version`), behavior-descriptive test names, and subprocess/ffmpeg-free domain unit tests.
- `e2e/` exercises multi-step command-line workflows covering refine-only sessions, locked prototype capture with the packaged skills, prototype-to-app conversion with re-sync, and capture integrity enforcement.
