---
name: codex-pair
description: >-
  Pair with local Codex CLI for heavy coding or migrations, test-guarded fix
  loops, code/diff read-only review, parallel --worktree tracks, or peer
  collaboration (joint design, doc/rule co-review, second opinions).
---

# Codex Pair

Pair **Antigravity** with **local Codex CLI** via `codex_run.py` in two modes: **Delegation** (Antigravity owns exploration, design, blueprints, verification, and Git merging; Codex handles heavy execution or code audits) and **Peer collaboration** (equal second-model perspective for joint design, doc/rule co-review, or open-ended trade-offs).

## Dispatch Gate

Keep routine codebase exploration and small or ambiguous edits in Antigravity. Use Codex for:

**Delegation**:
- **Blueprint-ready heavy coding or migrations**: large mechanical refactors or multi-file implementations once target files and interfaces are locked.
- **Test-guarded fix loops**: driving a failing test suite to green while keeping assertions intact.
- **Code / diff read-only or adversarial review**: a fresh second-model audit of code diffs or source files checking correctness/spec drift (`standard`) or actively attacking assumptions, failure modes, and boundaries (`adversarial`).
- **Parallel `--worktree` tracks**: isolated side tasks running while Antigravity works elsewhere.

**Peer collaboration** (when working *with* Codex on architecture, specs/rules/docs, or open-ended trade-offs):
- **Unanchored co-review & joint design**: independent second-model critique or brainstorming without locking a blueprint or forcing a code-audit schema.

**Code review branch**: For code/diff `read-only` or adversarial audits, read [`references/review.md`](references/review.md) **before** writing the prompt — it defines standard vs adversarial modes, `--receipt review` structured JSON output, and the finding-verification bar.

**Peer collaboration branch**: For joint design, doc/rule co-review, or open-ended second opinions, read [`references/peer.md`](references/peer.md) **before** writing the prompt — it governs **unanchored framing**, freeform Markdown output (no `--receipt`), optional 1-round `resume` cross-examination, and consensus/divergence synthesis.

**Worktree & multi-wave branch**: Whenever a task uses `--worktree` or multi-wave dependent subtasks, read [`references/worktree.md`](references/worktree.md) **before** writing prompts or dispatching Wave 1 — it governs `HEAD`-fork constraints, worktree prompt requirements, `resume` paths, Tier 1 patch merges, and Tier 2 DAG integration branches.

## Thread Isolation

**One task per thread.** Track `task -> thread_id` per active task and discard the mapping once verified and closed.

- **`resume` (`tight loop` / `cross-examination`)**: Use only for targeted follow-ups on the **same** task (1–3 rounds max for fix loops; 1 round max for peer cross-examination when substantive divergences emerge).
- **`fork` (`branch thread`)**: Branch an existing thread into a new thread (both `exec` and `app-server`) to test an alternative approach or fork into `--worktree` without mutating the source thread or re-reading the codebase from scratch.
- **`start` (`fresh thread`)**: Start fresh for every new feature/bug, every independent `read-only` review or peer session (isolating it from prior confirmation bias), and any `tight loop` that stalls or drifts after 2–3 rounds (distill current state into a crisp new **blueprint** first).

## Workflow

### 1. Lock the blueprint or framing (Antigravity)

Inspect the relevant codebase or source files directly in Antigravity before writing any prompt.

**Done when** the setup names:
- *Coding / fixes*: exact target files, interfaces/signatures, edge cases, constraints, exact verification commands, and (for non-worktree `workspace-write`) a `git status --short` check confirming no overlapping uncommitted user edits (if target files are dirty, confirm with the user or isolate via `--worktree`).
- *Code / diff review*: exact diff or files in scope, spec or invariants to check against, review mode, and focus areas.
- *Peer collaboration*: follow [`references/peer.md`](references/peer.md) (**unanchored framing** — user goal, constraints, and source pointers without leaking Antigravity's draft conclusions).

### 2. Write the prompt file

Write the task prompt to `<Artifact Directory Path>/scratch/<task>_prompt.md` using **sparse pointers** (exact file paths, line ranges, shared spec notes, commit SHAs) so Codex reads source files directly instead of consuming duplicated context. Attach screenshots, mockups, or diagrams via repeatable `--image <file>` when visual context matters.

**Done when** the prompt file is self-contained and carries the full **blueprint** (or **unanchored framing** for peer collaboration) via sparse pointers.

### 3. Dispatch asynchronously

Run [codex_run.py](./scripts/codex_run.py) (`~/.gemini/config/skills/codex-pair/scripts/codex_run.py`, or `python <skill_dir>/scripts/codex_run.py` on Windows rather than relying on `+x` shebang) via `run_command` with `BypassSandbox: true` (required for OpenAI API access and `~/.codex` auth; obtain user confirmation first). Always pass `--cwd <project_or_common_dir>` so Codex loads the relevant `AGENTS.md`, `README.md`, and config.

```bash
# Start a fresh thread
~/.gemini/config/skills/codex-pair/scripts/codex_run.py start \
  --cwd /abs/project/path \
  --prompt-file /abs/path/to/prompt.md

# Resume a tight loop or peer cross-examination
~/.gemini/config/skills/codex-pair/scripts/codex_run.py resume \
  --cwd /abs/project/path \
  --thread-id <UUID> \
  --prompt-file /abs/path/to/followup_prompt.md

# Fork an existing thread into a new branch
~/.gemini/config/skills/codex-pair/scripts/codex_run.py fork \
  --cwd /abs/project/path \
  --thread-id <UUID> \
  --prompt-file /abs/path/to/branch_prompt.md
```

Flag policy (run `codex_run.py <start|resume|fork|watch|status|steer|interrupt|runs|worktrees|prune> --help` for full flags):
- Leave `--model`, `--effort`, and `--profile` unset to inherit `~/.codex/config.toml` unless overriding; pass repeatable `-c key=value` for targeted config overrides.
- Default `--mode` is `workspace-write`; pass `--mode read-only` for code reviews and peer collaborations; pass `--mode full-access` **only** when out-of-workspace writes are explicitly approved by the user.
- Pass `--receipt review` (code/diff reviews only; omit for peer/doc discussions) or `--receipt task` / `--output-schema <file>` for schema-validated structured JSON output (`receipt.json`, `receipt_valid=true`; review receipts also run a zero-token file/line grounding pre-check surfacing `grounding_warnings`).
- Pass repeatable `--image <file>` to attach local screenshots, mockups, or diagrams (works on `exec`, `app-server`, and `steer`).
- Pass `--backend app-server` on long or drift-prone runs where mid-turn `status` / `steer` / `interrupt` control is useful (default `exec`; wrapper-managed `--worktree` works on **both** `exec` and `app-server` for `start`/`fork`, while `resume --worktree` is rejected).
- Pass `--idle-timeout <sec>` on hang-prone runs to abort cleanly after N silent seconds while preserving `thread_id` and logs; pass `--ephemeral` for one-shot peer queries that will not need `resume`; pass `--trust` (`exec` only) **only** when explicitly approved to persist project trust for project-local `.codex` config/MCP; pass `--skip-git-repo-check` for non-Git directories; pass `--watch-terminal` only when the user asks for a live Terminal window.

Set `WaitMsBeforeAsync: 500` and a reasonable `NotificationTimeoutSeconds` (e.g., `600`–`900` for typical runs; higher for large migrations) so stalled runs trigger a wakeup without polling. Keep the dispatch acknowledgment (and any parallel intermediate wakeups) to one sentence, and **stop calling tools** to wait passively for the automatic completion notification (inspect `events.jsonl` only when diagnosing a failure).

**Done when** the background run is launched with `WaitMsBeforeAsync: 500` and `NotificationTimeoutSeconds` set, and the turn ends cleanly.

### 4. Verify exhaustively & report

Treat Codex's `report.md` and `receipt.json` as claims, not proof (when `--receipt` / `--output-schema` is used, confirm `receipt_valid=true` and inspect any `grounding_warnings`; if invalid, inspect `receipt_errors` and `report.md`):

1. *Coding / fixes*: review the wrapper's `=== GIT DIFF SUMMARY ===` first, then inspect the full `git diff` (or every changed file in non-Git directories) against every requirement in the **blueprint**, and run the verification commands directly with assertions intact.
   *Code / diff review*: verify every finding in `receipt.json` (triaging any `grounding_warnings` immediately) against the actual source files before surfacing it.
   *Peer collaboration*: verify every factual file/config claim against actual source files; if substantive divergences emerge against Antigravity's own analysis, run at most one `resume` cross-examination round (skip if aligned), then synthesize consensus, genuine divergences with each side's rationale, and open decisions.
2. If gaps remain in a coding/fix task, stay in the **tight loop** via `resume` with targeted corrections (or distill current state and `start` fresh after 2–3 stalled rounds).
3. Once verified, discard the `task -> thread_id` mapping and send an **outcome-only reply** in the user's language covering: what changed (or verified findings / dual-perspective synthesis), key files, independent verification results, and any next decision needed from the user. Keep orchestration metadata (run/prompt/worktree paths, `thread_id`, exit codes, timings) internal unless debugging an error/conflict or explicitly asked.

**Done when** every requirement or factual claim is verified against actual files/tests, the `task -> thread_id` mapping is discarded, and the outcome-only reply is sent.

## Live Control & Recovery

- **Mid-turn `status` / `steer` / `interrupt`** (`--backend app-server` only): when the user asks to check progress, redirect a running turn, or stop early, run `codex_run.py status`, `codex_run.py steer --message "..."` (supports `--message-file` and repeatable `--image`), or `codex_run.py interrupt` (do not poll on a timer; an interrupted turn exits with code `5` while preserving the thread and logs for `resume`).
- **Multi-run, worktree & cleanup inspection**: run `codex_run.py runs` (or `runs --active` / `--json`, includes normalized token usage) to list concurrent or recent sessions, `codex_run.py worktrees` (or `--existing-only` / `--dirty-only` / `--json`) to audit lingering Git worktrees, and `codex_run.py prune --days 14 --keep 20` (supports `--dry-run`) to clean old finished archives while leaving active runs untouched.
- **`locked_by_desktop` (exit code `4`)**: ChatGPT/Codex desktop holds the thread's `active writer` lock. Pause and ask the user to switch away from or close that thread in the desktop app, then retry `resume` on the same `thread_id`.
