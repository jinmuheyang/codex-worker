# Read-Only & Adversarial Code Review

Reference for independent `read-only` code reviews and adversarial audits. Always run reviews in a **fresh thread** (`start`, isolated from any coding thread) with `--mode read-only --receipt review`.

**Scope**: code diffs, source files, and implementation audits. For open-ended design debates, architecture trade-offs, or doc/rule co-reviews, use [`references/peer.md`](peer.md) instead (without `--receipt review`).

## Review Modes

Pick the mode that matches the risk level of the change:

- **Standard (`mode: "standard"`)**: Check the diff or target files against the spec/blueprint for logic bugs, regressions, edge cases, null/error handling, race conditions, and contract mismatches.
- **Adversarial (`mode: "adversarial"`)**: Start from the premise that the change has hidden flaws and actively try to break it. Attack architectural assumptions, failure/retry/rollback paths, auth/permission/trust boundaries, untrusted or boundary inputs, concurrency/ordering hazards, partial-failure state corruption, and spec loopholes. Skip style nitpicks or checks already enforced by linters or typecheckers.

## Prompt & Dispatch

1. Write the prompt file using **sparse pointers**:
   - Exact scope (e.g., `git diff <base>...HEAD`, commit SHA, or explicit file list).
   - Spec, blueprint, or invariants to check against.
   - Chosen mode (`standard` or `adversarial`) and any user-specified focus areas.
   - Instruction to ground every finding in an exact `file`, `line` (plus optional `end_line` for spans), `confidence` (`high` / `medium` / `low`), and concrete trigger/impact (report an empty `findings` array rather than inventing low-value nitpicks).
2. Dispatch with structured JSON receipt enforcement:
   ```bash
   ~/.gemini/config/skills/codex-pair/scripts/codex_run.py start \
     --cwd /abs/project/path \
     --mode read-only \
     --receipt review \
     --prompt-file /abs/path/to/review_prompt.md
   ```
   (`--receipt review` binds `schemas/review-receipt.json`, validates the output against the schema, saves valid JSON to `receipt.json`, and runs a zero-token grounding pre-check verifying cited file paths and line bounds. On Windows, invoke via `python <skill_dir>/scripts/codex_run.py ...` instead of relying on `+x` shebang.)

## Exhaustive Finding Verification (Antigravity)

Treat every entry in `receipt.json` (`findings[]`) as a hypothesis, not proof (confirm `receipt_valid=true` and check `grounding_check` / `grounding_warnings` first; if invalid, inspect `receipt_errors` and `report.md`):

1. Inspect any `grounding_warnings` (missing paths or out-of-range `line`/`end_line`) first, then open the cited `file` and surrounding context for **every** finding (triaging `critical` → `low` and `high` → `low` confidence) to confirm whether the defect actually exists in the current code.
2. Drop false positives or misread lines silently from the user's actionable list (note briefly if all candidate findings turned out to be false positives).
3. Present verified findings ordered by severity (`critical` → `low`), with concrete file/line references, verified impact, and recommended fix, plus any real `residual_risks`.

**Done when** every finding in `receipt.json` has been checked against the source files, false positives are filtered out, and the outcome-only review summary is delivered.
