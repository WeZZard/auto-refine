# Playtest Ledger Template (`playtest-ledger.md`)

Initialize the ledger file declared in `.auto-refine/config.json` (`ledger_path`,
default `playtest-ledger.md`, or target-scoped `playtest-ledger-<target>.md`
when running parallel worktrees such as `--ledger-target iphone` /
`--ledger-target ipad`) using the structure below and update it after
every wave checkpoint.

```markdown
# <APP_NAME> Auto-Refine Visual QA Ledger

## 1. Design Charter & Static Invariants
- **Platform:** `<platform>` (`<target_devices>`)
- **Design Standard:** `<hig_standard>`
- **Core Principles:**
  1. `<Principle 1>`
  2. `<Principle 2>`
- **Static Invariants:** `<static_check_command>`

---

## 2. Round Status Matrix

| Round | Focus Area | Device / Orientation | Status | Audited Frames | Defects Found & Fixed |
| --- | --- | --- | --- | --- | --- |
| R1 | `<scenario_id>` | `<target>` | PASS | `.auto-refine/runs/round_01/audited/frame_00120.png, ...` | `<short summary or None>` |

---

## 3. Wave-by-Wave Findings & Fixes

### Wave 1 (R1–R5) — `<Theme>`
- **Commit:** `<git_sha>` (`<full_test_command> PASS`)
- **R1 (`<scenario_id>`) — PASS (Fixed):** `<defect description, visual evidence frame IDs, root cause, fix location [file.ext](file:///abs/path#L10-L20), and re-verification frame IDs>`

---

## 4. Deferred Architectural Follow-Ups
- `<Concrete evidence, affected file counts/paths, and next milestone scope if any systemic gap was intentionally deferred>`

---

## 5. Campaign Summary
- **Completed At:** `<YYYY-MM-DD HH:MM TZ>`
- **Total Rounds:** `<N / N PASS>`
- **Full Regression Gate:** `<PASS + test scope>`
- **Device / Deploy Smoke:** `<outcome>`
```
