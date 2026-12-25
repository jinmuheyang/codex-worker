# Worktree & Multi-Wave Orchestration

Reference for `--worktree` tasks and multi-wave dependent subtasks. All Git inspection, merging, committing, and cleanup stay in Antigravity. (On Windows, invoke via `python <skill_dir>/scripts/codex_run.py ...` instead of relying on `+x` shebang.)

## Worktree Guardrails

Every `--worktree` run obeys four rules:

1. **Wrapper-managed fork from `HEAD`**: `codex_run.py --worktree` creates a deterministic detached Git worktree (`~/.gemini/codex-pair-worktrees/<run_name>/<repo>`, configurable via `--worktrees-root`) from Git `HEAD` before launching Codex — works on **both** `exec` and `app-server` backends for `start` and `fork` (preserving subdirectories inside monorepos), with zero path collision under concurrent dispatch. Uncommitted working-tree edits in the main repo remain invisible to it.
2. **Deterministic tracking & diff summary**: `codex_run.py` records `worktree_path`, `worktree_repo_root`, `base_head`, `worktree_head`, and `diff_summary` (`=== GIT DIFF SUMMARY ===`) automatically in `meta.json` and stdout (and auto-cleans empty unused worktrees on immediate startup failures like `network_error` or `locked_by_desktop`); pair with `--receipt task` and leave changes uncommitted unless explicitly authorized.
3. **Resume by path, not `--worktree`**: `codex_run.py` rejects `resume --worktree` upfront. To continue inside an existing worktree, pass `--cwd <existing_worktree_path>` **without** `--worktree`.
4. **Inspect before merge, audit & clean up via Git**:
   - Review `=== GIT DIFF SUMMARY ===`, `git -C <worktree_path> status --short`, and `git -C <worktree_path> diff`, plus main-repo `git status` for conflicting edits; preserve unrelated uncommitted user changes.
   - Use `codex_run.py worktrees --existing-only` (or `--dirty-only`) to audit lingering worktrees across runs.
   - Keep worktrees on disk until merge and verification pass (or the user explicitly confirms discarding them).
   - Remove worktrees only with `git -C <main_repo> worktree remove [--force] <worktree_path>` followed by `git -C <main_repo> worktree prune` (not `rm -rf`).

## Tier 1: Single-Wave Patch (Default)

Use for 1–2 independent or exploratory tracks where changes should stay uncommitted (no extra branches or commits).

1. **Dispatch & verify**: Run each track with `--worktree`, then inspect every worktree diff and test output directly against its **blueprint**.
2. **Report & get approval**: Present the verified summary and ask for confirmation before applying changes to the main workspace.
3. **Clean patch apply**: After approval, pre-check tracked diffs (`git -C <worktree_path> diff`) with `git apply --check`, apply via `git apply --3way` in the main repo, copy only in-scope untracked files (excluding build/cache artifacts), and re-run verification checks in the main workspace.
4. **Cleanup**: Remove the worktree with `git worktree remove` + `git worktree prune` only after main-workspace verification passes.

**Done when** tracked diffs and in-scope untracked files are applied cleanly to the main workspace, main-workspace verification passes, and the temporary worktree is pruned.

## Tier 2: Multi-Wave DAG (Local Integration Branch)

Use for complex specs where later waves depend on earlier waves being present in `HEAD`.

### 1. Plan the DAG & get one upfront approval

Decompose the spec into a task graph (DAG) with explicit dependencies and wave **frontiers** (only currently unblocked subtasks). Request **one upfront confirmation** (or accept an explicit user instruction) to create a dedicated **local integration branch** (e.g., `codex/<task>` — off `main`, preserving unrelated uncommitted edits) and run waves automatically on it.

**Done when** the user approves the integration branch and auto-flow (no wave starts before approval).

### 2. Advance frontier by frontier

For each wave:
1. Dispatch only the unblocked **frontier** concurrently via `--worktree` from the integration branch.
2. Confirm every completed worktree branched from the current integration branch tip (`HEAD`), inspect its full diff, and verify its acceptance checks.
3. Merge and commit each verified wave onto the local integration branch to update `HEAD` and unlock the next frontier. Keep intermediate wave wakeups to one sentence.

**Done when** every node in the DAG is verified and committed on the local integration branch.

### 3. Single review pass, consolidated fix & cleanup

1. Run **one fresh `read-only` review** across the full integration branch diff.
2. Consolidate all valid findings into **a single fresh session** (or fix directly in Antigravity) rather than resuming multiple stale wave threads; re-verify all checks after fixes land.
3. Clean up all temporary task worktrees with `git worktree remove` + `git worktree prune`.

### 4. Hard stop boundary

Stop at the verified local integration branch and present the **outcome-only reply** for user review. Leave `main`, `git push`, and PRs untouched unless explicitly requested by the user.

**Done when** the integration branch is verified, reviewed, fixed, temporary worktrees are pruned, and no remote/main-branch mutations occurred.
