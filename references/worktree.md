# Worktree & Multi-Wave Orchestration

Reference for `--worktree` tasks and multi-wave dependent subtasks. All Git inspection, merging, committing, and cleanup stay in Antigravity.

## Worktree Guardrails

Every `--worktree` run obeys four rules:

1. **Forks from `HEAD`**: `codex exec --worktree` creates a persistent worktree (e.g., `~/.codex/worktrees/<id>/<repo>`) from Git `HEAD` — uncommitted working-tree edits in the main repo are invisible to it.
2. **Track worktree path & leave changes uncommitted**: `codex_run.py` auto-captures `worktree_path` and `base_head` in `meta.json` and stdout by diffing `git worktree list` around the run; pair with `--receipt task` (or instruct Codex to report `pwd`, base `HEAD`, and `git status --short`) and leave changes uncommitted unless explicitly authorized.
3. **Resume by path, not `--worktree`**: To continue inside an existing worktree, pass `--cwd <existing_worktree_path>` **without** `--worktree` (passing `--worktree` spawns a second worktree).
4. **Inspect before merge, clean up via Git**:
   - Inspect `git -C <worktree_path> status --short` and `git -C <worktree_path> diff`, plus main-repo `git status` for conflicting edits; preserve unrelated uncommitted user changes.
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
2. Consolidate all valid findings into **a single fresh worker** (or fix directly in Antigravity) rather than resuming multiple stale wave threads; re-verify all checks after fixes land.
3. Clean up all temporary task worktrees with `git worktree remove` + `git worktree prune`.

### 4. Hard stop boundary

Stop at the verified local integration branch and present the **outcome-only reply** for user review. Leave `main`, `git push`, and PRs untouched unless explicitly requested by the user.

**Done when** the integration branch is verified, reviewed, fixed, temporary worktrees are pruned, and no remote/main-branch mutations occurred.
