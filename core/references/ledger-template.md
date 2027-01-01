# Quality Assurance Ledger Template

Use this structure at the project's configured `ledger_path`. The default is `qa-ledger.md` or `qa-ledger-<target>.md` when `--ledger-target` is set. Keep build IDs, revisions and runnable locations for all attempts, including repairs. Update the ledger after every wave checkpoint.

```markdown
# <APP_NAME> Auto-Refine Quality Assurance Ledger

## 1. Design Charter & Static Invariants
- **Platform:** `<platform>` (`<target_devices>`)
- **Design Standard:** `<hig_standard>`
- **Core Principles:**
  1. `<Principle 1>`
  2. `<Principle 2>`
- **Static Invariants:** `<static_check_command>`

---

## 2. Round Status Matrix

| Round and integrated build | Paths and steps covered | Device / Orientation | Status | Audited Frames | Defects Found & Fixed |
| --- | --- | --- | --- | --- | --- |
| R1 · b01 | `<paths passed / total> · <steps passed / total>` | `<target>` | PASS | `<per-path evidence index>` | `<short summary or None>` |

---

## 3. Wave-by-Wave Findings & Fixes

### Wave 1 (R1) — `<Theme>`
- **Commit:** `<git_sha>` (`<full_test_command> PASS`)
- **R1 · `<build_id>` · `<journey_id>` · step `<position>` · `<edge_id>` — PASS (Fixed)** `<defect description, visual evidence frame IDs, root cause, fix location [file.ext](file:///abs/path#L10-L20), and re-verification frame IDs>`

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
