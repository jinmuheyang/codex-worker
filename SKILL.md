---
name: codex-worker
description: >-
  Delegate to local Codex CLI for heavy coding or migrations, test-guarded
  fix loops, independent or adversarial read-only review, or parallel
  --worktree tracks.
---

# Codex Worker

Pair **Antigravity** (research, design, small/ambiguous edits, verification, and Git merging) with **local Codex CLI** (focused heavy execution and independent review) so Codex quota lands only where it adds clear value.

## Dispatch Gate

Keep codebase exploration, architectural design, and small or ambiguous edits in Antigravity. Dispatch to Codex only for:

- **Blueprint-ready heavy coding or migrations**: large mechanical refactors or multi-file implementations once target files and interfaces are locked.
- **Test-guarded fix loops**: driving a failing test suite to green while keeping assertions intact.
- **Fresh read-only or adversarial review**: a second-model pass checking correctness/spec drift (standard) or actively trying to break assumptions, failure modes, and boundaries (adversarial).
- **Parallel `--worktree` tracks**: isolated side tasks running while Antigravity works elsewhere.

**Review branch**: For `read-only` or adversarial reviews, read [`references/review.md`](references/review.md) **before** writing the prompt — it defines standard vs adversarial modes, `--receipt review` structured JSON output, and the finding-verification bar.

**Worktree & multi-wave branch**: Whenever a task uses `--worktree` or multi-wave dependent subtasks, read [`references/worktree.md`](references/worktree.md) **before** writing prompts or dispatching Wave 1 — it governs `HEAD`-fork constraints, worktree prompt requirements, `resume` paths, Tier 1 patch merges, and Tier 2 DAG integration branches.

## Thread Isolation

**One task per thread.** Track `task -> thread_id` per active task and discard the mapping once verified and closed.

- **`resume` (`tight loop`)**: Use only for targeted follow-ups on the **same** task (1–3 rounds max).
- **`start` (`fresh thread`)**: Start fresh for every new feature/bug, every independent `read-only` review (isolating it from the coding thread's confirmation bias), and any `tight loop` that stalls or drifts after 2–3 rounds (distill current state into a crisp new **blueprint** first).

## Workflow

### 1. Lock the blueprint (Antigravity)

Inspect the relevant codebase directly in Antigravity and settle a **blueprint** before writing any prompt.

**Done when** the blueprint names:
- *Coding / fixes*: exact target files, interfaces/signatures, edge cases, constraints, and exact verification commands.
- *Read-only / adversarial review*: exact diff or files in scope, spec or invariants to check against, review mode, and focus areas.

### 2. Write the prompt file

Write the task prompt to `<Artifact Directory Path>/scratch/<task>_prompt.md` using **sparse pointers** (exact file paths, line ranges, shared spec notes, commit SHAs) so Codex reads source files directly instead of consuming duplicated context.

**Done when** the prompt file is self-contained and carries the full **blueprint** via sparse pointers.

### 3. Dispatch asynchronously

Run [codex_run.py](./scripts/codex_run.py) (`~/.gemini/config/skills/codex-worker/scripts/codex_run.py`) via `run_command` with `BypassSandbox: true` (required for OpenAI API access and `~/.codex` auth; obtain user confirmation first). Always pass `--cwd <project_root>` so Codex loads the project's `AGENTS.md`, `README.md`, and config.

```bash
# Start a fresh thread
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py start \
  --cwd /abs/project/path \
  --prompt-file /abs/path/to/prompt.md

# Resume a tight loop
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py resume \
  --cwd /abs/project/path \
  --thread-id <UUID> \
  --prompt-file /abs/path/to/followup_prompt.md
```

Flag policy (run `codex_run.py <start|resume|watch|status|steer|interrupt> --help` for full flags):
- Leave `--model` and `--effort` unset to inherit `~/.codex/config.toml` unless overriding.
- Default `--mode` is `workspace-write`; pass `--mode read-only` for review; pass `--mode full-access` **only** when out-of-workspace access is explicitly approved by the user.
- Pass `--receipt review` (reviews) or `--receipt task` / `--output-schema <file>` when compact structured JSON output (`receipt.json`) improves verification.
- Pass `--backend app-server` on long or drift-prone non-worktree runs where mid-turn `status` / `steer` / `interrupt` control is useful (default `exec`, required for `--worktree`).
- Pass `--skip-git-repo-check` for non-Git directories; pass `--watch-terminal` only when the user asks for a live Terminal window.
- Leave `--open` unset during loops so the desktop app cannot take the `active writer` lock before verification completes (pass `--open` only for guaranteed one-shot runs).

Set `WaitMsBeforeAsync: 500` for any non-trivial run, keep the dispatch acknowledgment (and any parallel intermediate wakeups) to one sentence, and **stop calling tools** to wait passively for the automatic completion notification (no polling timers; inspect `events.jsonl` only when diagnosing a failure).

**Done when** the background run is launched with `WaitMsBeforeAsync: 500` and the turn ends cleanly.

### 4. Verify exhaustively, hand off & report

Treat Codex's `report.md` and `receipt.json` as claims, not proof:

1. *Coding / fixes*: inspect the full `git diff` (or every changed file in non-Git directories) against every requirement in the **blueprint**, and run the verification commands directly with assertions intact.
   *Read-only / adversarial review*: verify every finding in `receipt.json` against the actual source files before surfacing it.
2. If gaps remain, stay in the **tight loop** via `resume` with targeted corrections (or distill current state and `start` fresh after 2–3 stalled rounds).
3. Once verified, execute `open "codex://threads/<thread_id>"` so the finished thread opens in ChatGPT/Codex desktop (unless the user opted out), and discard the `task -> thread_id` mapping.
4. Send an **outcome-only reply** in the user's language covering: what changed (or verified findings), key files, independent verification results, and any next decision needed from the user. Keep orchestration metadata (run/prompt/worktree paths, `thread_id`, `open_cmd`, exit codes, timings) internal unless debugging an error/conflict or explicitly asked.

**Done when** every blueprint requirement is verified against actual files/tests, the thread is handed off to desktop (unless opted out), and the outcome-only reply is sent.

## Live Control & Recovery

- **Mid-turn `status` / `steer` / `interrupt`** (`--backend app-server` only): when the user asks to check progress, redirect a running turn, or stop early, run `codex_run.py status`, `codex_run.py steer --message "..."` (or `--message-file`), or `codex_run.py interrupt` (do not poll on a timer; an interrupted turn exits with code `5` while preserving the thread and logs for `resume`).
- **`locked_by_desktop` (exit code `4`)**: ChatGPT/Codex desktop holds the thread's `active writer` lock. Pause and ask the user to switch away from or close that thread in the desktop app, then retry `resume` on the same `thread_id`.
- **Live sidebar from turn 1 (opt-in)**: Have the user create a thread in the desktop app, switch away from it, and supply its `thread_id` UUID to drive via `resume --thread-id <UUID>`.
