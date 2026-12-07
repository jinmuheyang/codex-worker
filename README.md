# codex-worker

Antigravity global skill for selectively orchestrating local OpenAI Codex CLI (`codex exec` / `codex exec resume`) with zero polling, `--worktree` isolation, and two-tier multi-wave workflows.

## Highlights

- **Quota-aware role split**: Antigravity acts as Lead Architect, Primary Implementer, Explorer, Merger & Reviewer; Codex CLI is selectively dispatched for well-specified heavy coding/migrations, test-guarded bug-fix loops, independent `read-only` code review, and parallel `--worktree` tasks.
- **Auto CLI discovery & inherited desktop config**: Finds `codex` from `--codex-bin`, `CODEX_BIN`, `PATH`, `/Applications/ChatGPT.app`, `/Applications/Codex.app`, or Homebrew, and inherits `~/.codex/config.toml` model and reasoning defaults.
- **Zero-polling execution & network preflight**: Runs asynchronously with fast HTTPS preflight checks and early startup reconnect abort to prevent orphan threads.
- **Lock-safe desktop integration**: Keeps `watch` terminal popups and post-exit desktop `open` opt-in (`--watch-terminal`, `--open`) so `resume` loops never collide with the desktop `active writer` lock (`exit code 4` detection included).
- **Two-tier worktree orchestration**: Supports lightweight Tier 1 uncommitted worktree patches and Tier 2 DAG-scheduled multi-wave execution on a dedicated local integration branch.
- **Clean user-facing reporting**: Focuses final replies on code changes, test/verification results, and decisions needed from the user while keeping low-level orchestration metadata out of the way.

## Requirements

- **Python 3** (standard library only; no third-party pip packages required)
- **OpenAI Codex CLI** installed locally (standalone `codex` or bundled inside `ChatGPT.app` / `Codex.app`) and signed in
- **Git** (required only when using `--worktree` or Tier 2 branch orchestration)

## Installation

Clone this repository directly into your global Antigravity skills directory:

```bash
git clone https://github.com/jinmuheyang/codex-worker.git ~/.gemini/config/skills/codex-worker
```

Verify CLI discovery and flags with a dry run:

```bash
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py start --cwd /tmp --dry-run
```

## Repository Structure

- [SKILL.md](./SKILL.md) — Core skill definition, dispatch gate, thread isolation, and zero-polling workflow
- [references/worktree.md](./references/worktree.md) — Progressive-disclosure reference for `--worktree` guardrails and Tier 1 / Tier 2 multi-wave DAG orchestration
- [GUIDE.md](./GUIDE.md) — Practical usage guide (scenarios, defaults, pitfalls, and terminal quick reference in Chinese)
- [scripts/codex_run.py](./scripts/codex_run.py) — Zero-polling Python wrapper around `codex exec`, `codex exec resume`, and `watch`
