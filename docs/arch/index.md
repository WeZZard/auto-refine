# Index of Architecture

## Table of Contents

Report Subsystem
Cluster & Pipeline Refinements
Product A to Product B

## Report Subsystem

1. AR-1: Device display profile capture and fallback inference pipeline.
2. AR-2: Entrance frame visual difference classifier in `build_report.py`.
3. AR-3: Offline HTML responsive three-column and dual-bound sizing runtime.
4. AR-7: Single-root `exploration_map.json` schema and write-time guardrails (`exploration_map.py`).
5. AR-8: Root-anchored Sugiyama graph layout, minimal dashed bridging, and self-loop deduplication (`build_report.py`).
6. AR-9: Tolerant legacy run discovery and fallback counter aggregation (`serve_reports.py`).
7. AR-10: Structured `what_changed` defect schema, write-time copy hygiene guardrails, and defect card rendering (`exploration_map.py`, `build_report.py`).
8. AR-11: Mobile native-map gesture engine, inertial viewport physics, and report-aligned screen inspector sheet (`build_report.py`).
9. AR-15: Session-vs-round provenance recording, retroactive multi-source round reconstruction, per-round report packaging, and Sessions Hub catalog (`exploration_map.py`, `refine_controller.py`, `build_report.py`, `serve_reports.py`).

## Cluster & Pipeline Refinements

1. AR-4: Provider scope isolation and multi-node cluster sync auditing (`record_macos_probe.py`).
2. AR-5: Single-pass coded frame pool extraction, window directory archiving, and controller session ergonomics.
3. AR-6: Isolated-keychain PKCS#12 auto-extraction and bundled release secret provisioning (`tools/setup_release_secrets.py`, `core/scripts/build_macos_probe.py`, `.github/workflows/release-macos-recorder.yml`).
4. AR-12: Exception-safe Core Animation `presentationLayer`, time-conversion, and layer-property inspection across iOS and macOS continuity probes (`AutoRefineContinuityProbe.m`, `AutoRefineMacContinuityProbe.m`).
5. AR-13: Lossless `SKILL.md` reference partitioning, controller `bootstrap-session` / `finalize-session` helpers, and `24,000`-byte build-time enforcement (`core/prompts/auto-refine.skill.md`, `core/references/`, `core/scripts/refine_controller.py`, `tools/build_plugins.py`).
6. AR-14: Machine-local FIFO test-time queue, hardware host-ID inspection, and per-target merge queues (`core/scripts/work_queue.py`).
7. AR-16: Capability- and exclusive-isolation-gated external test offload, iOS/iPadOS read-only doctor preflight, symlink-safe workspace staging, and zero-`ffmpeg` audit-plan path rebasing (`core/scripts/record_ios_probe.py`, `core/scripts/stage_workspace.py`, `core/scripts/prepare_audit_jobs.py`).

## Product A to Product B

1. AR-17: Product A + instructions → Product B: paired interaction capture, per-interaction blind judging, and coverage reporting (proposed; `docs/arch/product-a-to-product-b.md`).
