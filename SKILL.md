---
name: codex-worker
description: >-
  Selectively dispatch well-specified heavy coding, test-guarded fix loops,
  independent read-only code review, or parallel --worktree tasks to the local
  Codex CLI (auto-discovered from ChatGPT/Codex desktop app bundles or PATH)
  with zero polling, configurable permission modes (default workspace-write),
  and inherited desktop model configuration. Use when Antigravity acts as lead
  architect, primary implementer, and reviewer while delegating targeted
  execution or second-opinion review to local Codex.
---

# Codex Worker Orchestration

Use this skill to pair **Antigravity as Lead Architect, Primary Implementer & Reviewer** (codebase research, architectural and blueprint-level design, small/ambiguous edits, independent verification, and clear user-facing summaries) with **local Codex CLI as Selective Executor & Strict Reviewer** (well-specified heavy coding/migrations, test-guarded bug-fix loops, independent `read-only` code review, and parallel `--worktree` tasks).

## Helper Script & Defaults

- Wrapper script: [codex_run.py](./scripts/codex_run.py) (`~/.gemini/config/skills/codex-worker/scripts/codex_run.py`)
- **CLI discovery**: Automatically locates `codex` from `--codex-bin`, `CODEX_BIN`, `PATH`, `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`, `/Applications/Codex.app/...`, or Homebrew paths.
- **Model & reasoning effort**: Inherits the user's desktop `~/.codex/config.toml` defaults unless explicitly overridden with `--model <slug>` or `--effort <level>`.
- **Permission modes (`--mode`)**:
  - `workspace-write` (**default**): Allows edits inside the target workspace (`approval_policy="never"`).
  - `read-only`: Enforces read-only inspection and summarization.
  - `full-access`: Bypasses sandbox and approvals (`--dangerously-bypass-approvals-and-sandbox`); use **only** when network/SSH/system access outside the workspace is explicitly required and approved by the user.
- **Other useful flags**: `--worktree` (isolated Git worktree), `--add-dir <dir>` (`start` only, repeatable), `--skip-git-repo-check` (for non-Git folders), `--ephemeral`, `--dry-run`, `--watch-terminal` (auto-open macOS Terminal running `watch`; disabled by default, pass when the user asks for live terminal monitoring), `--open` (auto-open the thread in ChatGPT/Codex desktop app immediately after Codex exits; disabled by default inside `codex_run.py` so the desktop app does not grab the `active writer` lock before Antigravity finishes verification/resumes), `--no-preflight` (skip preflight network check), `--timeout 21600` (6h default).
- **Network safety**: `codex_run.py` runs a fast preflight HTTPS check before spawning `codex` (and aborts early on repeated startup reconnect errors) so offline runs fail fast without leaving orphan threads or duplicate prompts.
- **Run archives**: Prompts, `events.jsonl`, `stderr.log`, `report.md`, and `meta.json` are stored outside the workspace under `~/.gemini/codex-worker-runs/<timestamp>-<job_id>/`.

## When to Dispatch to Codex

Conserve Codex quota by handling codebase exploration, design, and small or ambiguous edits directly in Antigravity. Dispatch to Codex only when its focused execution or second-opinion perspective adds clear value:
- **Well-specified heavy implementation or migration**: Large boilerplate edits, repetitive refactors, or multi-file mechanical changes where the blueprint is already nailed down.
- **Test-guarded bug-fix loops**: Fixing failures against an existing strict test suite (e.g., "make all tests pass without weakening assertions").
- **Independent `read-only` code review**: Having a second model inspect diffs/files for edge cases, race conditions, null/error handling, or spec mismatches.
- **Parallel `--worktree` side tasks**: Running an isolated secondary track in the background while Antigravity works on another part of the project.

## Session Isolation & Context Management

- **Never dump unrelated work into one Codex thread**: Reusing a single thread across unrelated tasks bloats input tokens (wasting Codex quota) and pollutes Codex's context.
- **When to `resume` an existing `thread_id`**: Only within the tight verification/fix loop of the **same** self-contained task (e.g., fixing 1–2 failing tests or missed edge cases from the previous turn, typically 1–3 rounds max).
- **When to `start` a fresh thread**:
  - Switching to a new feature, module, or independent bug.
  - Running an independent `read-only` code review (never reuse the coding thread, to avoid self-confirmation bias).
  - After 2–3 failed or drifting `resume` turns: abandon the stale `thread_id`, distill clean current state plus a crisp blueprint in Antigravity, and `start` fresh.
- **Per-task tracking**: Track `task -> thread_id` mappings separately per independent task and discard them once verified and closed.

## Core Workflow

1. **Research & Design Blueprint First (Antigravity)**:
   - Read the relevant files and codebase context directly in Antigravity first (do not spend Codex quota on open-ended repo surveys unless explicitly requested).
   - Keep small, exploratory, or ambiguous edits directly in Antigravity to avoid cross-agent handoff overhead.
   - Before dispatching to Codex, nail down a concrete, blueprint-level specification: exact target files, interfaces/signatures, edge cases, constraints, and exact verification commands.

2. **Prepare a Crystal-Clear Prompt File**:
   - Write the task prompt to a file in the conversation scratch directory (e.g., `<Artifact Directory Path>/scratch/codex_prompt.md`) to avoid shell quoting/length issues.
   - **Use sparse context pointers**: keep prompts lean by referencing exact file paths, line ranges, shared Antigravity-authored research/spec notes, and commit hashes instead of pasting large duplicated context into every Codex prompt (saves Codex input tokens).
   - Give Codex unambiguous, self-contained instructions (goal, exact file paths/interfaces, edge cases, and acceptance checks) so it succeeds in a single pass without wasteful `resume` retries.

3. **Dispatch with Zero Polling**:
   - Always pass `--cwd <project_root>` so Codex binds to the project and loads its `AGENTS.md`, `README.md`, and project config.
   - Use `--skip-git-repo-check` when running inside a directory that is not a Git repository; use `--worktree` when you want edits isolated in a managed Git worktree.
   - Run via `run_command` with `BypassSandbox: true` (required for Codex to reach OpenAI APIs and read `~/.codex` auth state) after user confirmation:
     - **Start a new session**:
       ```bash
       python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py start \
         --cwd /abs/project/path \
         --prompt-file /abs/path/to/codex_prompt.md
       ```
     - **Resume an existing session** (follow-up, pushback, or iteration):
       ```bash
       python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py resume \
         --cwd /abs/project/path \
         --thread-id <UUID> \
         --prompt-file /abs/path/to/followup_prompt.md
       ```
   - For tasks expected to take more than a few seconds, set `WaitMsBeforeAsync: 500` and **stop calling tools** to wait passively for automatic completion notification.
   - **Never poll** on a timer (`schedule`) while Codex is running, and **never** read `events.jsonl` unless debugging a crash or error.

4. **Verify Independently, Open After Finalization & Report Clearly**:
   - When woken up, review Codex's `report.md` critically and spot-check actual changed files, `git diff`, or test/metric outputs directly.
   - If the work is incomplete or off-track, diagnose the gap and call `resume --thread-id <UUID>` with targeted corrections (since `codex_run.py` does not auto-open the desktop app mid-loop, `resume` will not collide with the desktop `active writer` lock).
   - Once the task is verified and finalized (no further `resume` rounds needed), execute `open "codex://threads/<thread_id>"` internally so the completed thread opens in ChatGPT/Codex desktop for the user (unless the user asked not to open it).
   - **User-facing output hygiene**:
     - On normal completion, report concisely in the user's language focusing only on outcomes: what was done, key changed files, independent verification/test results, and any next step requiring user confirmation (e.g., worktree merge/cleanup).
     - Keep async dispatch acknowledgments and parallel intermediate wakeups to a brief single sentence.
     - By default, **omit** internal orchestration metadata from user-facing replies (`prompt.md` path, `run_dir`, `meta.json`, `thread_id`, `open_cmd`, `elapsed_seconds`, `exit_code`, temporary worktree paths, and routine isolation/cleanliness check boilerplate); keep them in internal context only.
     - Surface relevant metadata only when troubleshooting an error, `locked_by_desktop` conflict, or merge conflict, or when the user explicitly asks to inspect/debug orchestration details.

## Worktree Merge & Cleanup Workflow

`codex exec --worktree` forks from Git **`HEAD`** (it does **not** see uncommitted working-tree edits) and creates a persistent managed worktree (e.g., `~/.codex/worktrees/<id>/<repo>`) that remains on disk after exit. Antigravity owns all exploration and merging; never spend Codex quota on repo surveys or routine merges.

### Core Worktree Guardrails

1. **Require Worktree Reporting in Prompts**:
   - Instruct Codex to report its actual `pwd`, base `HEAD`/branch, and `git status --short` at the end of its response, and to leave changes uncommitted unless explicitly authorized otherwise.
2. **Inspect Before Merging**:
   - Always inspect the worktree directly (`git -C <worktree_path> status --short` and `git -C <worktree_path> diff`) and check the main repository's `git status` for conflicting edits before merging. Never overwrite unrelated uncommitted user changes.
3. **Resuming in the Same Worktree**:
   - Do **not** pass `--worktree` again on `codex_run.py resume` (passing `--worktree` creates a brand-new worktree). Instead, omit `--worktree` and pass `--cwd <existing_worktree_path>`.
4. **Safe Cleanup**:
   - Remove worktrees only with `git -C <main_repo> worktree remove [--force] <worktree_path>` followed by `git -C <main_repo> worktree prune` (never `rm -rf`), or via the Codex desktop UI.

### Two-Tier Merge & Multi-Wave Orchestration

- **Tier 1 — Single-Wave / Lightweight Tasks (Default)**:
  - Keep changes uncommitted (no extra branches or commits).
  - After user approval, pre-check tracked diffs with `git apply --check`, apply cleanly via `git apply --3way` in the main repo, copy only in-scope untracked files (excluding build/cache artifacts), and re-run verification checks in the main workspace (for simple cases, the user can also apply changes directly in the Codex desktop UI).
  - Never auto-delete worktrees on exit; clean up only after merge + verification pass, or after explicit user confirmation to discard.
- **Tier 2 — Multi-Wave / Complex Spec Tasks (Local Integration Branch Auto-Flow, Single Upfront Approval)**:
  - Model dependent subtasks as a **task graph (DAG)** and dispatch only the unblocked **frontier** concurrently via `--worktree`.
  - Because later waves depend on earlier waves being present in `HEAD`, request **one upfront confirmation** (or accept an explicit user instruction) to create a dedicated **local integration branch** (e.g., `codex/<task>` — never directly on `main`, and preserving unrelated uncommitted edits).
  - Once authorized, run the local pipeline automatically across waves: confirm each wave's worktree starts from the current integration branch tip (`HEAD`), verify and merge + commit each completed wave onto the local integration branch to unlock the next frontier, then after all waves complete run **one independent `read-only` review** and consolidate any fixes into **a single fresh worker (or Antigravity directly)** rather than resuming multiple stale threads, clean up the temporary task worktrees, and **stop at the verified local integration branch** for user review.
  - **Hard stop boundary**: Never auto-merge into `main`, `git push`, or open a PR unless explicitly requested by the user.

## Viewing Threads in ChatGPT / Codex Desktop

- **Live terminal progress (0 token cost, opt-in)**: Automatic Terminal `watch` popups are **OFF by default**. Pass `--watch-terminal` on `start` / `resume` when the user wants a macOS `Terminal.app` window auto-opened, or run manually anytime:
  ```bash
  python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py watch
  ```
- Sessions started via `codex exec` may not appear directly in the desktop sidebar by default.
- **Post-verification desktop open (prevents `active writer` lock conflicts)**: `codex_run.py` keeps immediate post-exit desktop opening **OFF by default** (pass `--open` only for one-shot runs that definitely will not need `resume`). Instead, Antigravity tracks `open_cmd` internally (also saved in `meta.json`) and executes it **after verification and all `resume` rounds are finalized**, without printing `open_cmd` or `thread_id` in normal replies unless desktop open fails or the user asks.
- **Handling `locked_by_desktop` (exit code `4`)**: If `codex_run.py resume` fails with `status: locked_by_desktop` (`already has an active writer`), the ChatGPT/Codex desktop app currently holds the thread's write lock. Ask the user to switch away from or close that thread in the desktop app, then retry `resume`.
- For silent, continuous visibility in the desktop sidebar from the start, create a thread in the desktop app, copy its `thread_id` UUID, and drive it using `codex_run.py resume --thread-id <UUID>`.
