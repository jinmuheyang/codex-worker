# codex-worker

Antigravity global skill for selectively orchestrating local OpenAI Codex CLI (`codex exec` / `codex exec resume`) with zero polling, `--worktree` isolation, and two-tier multi-wave workflows.

## Highlights

- **Quota-aware role split**: Antigravity acts as Lead Architect, Primary Implementer, Explorer, Merger & Reviewer; Codex CLI is selectively dispatched for well-specified heavy coding/migrations, test-guarded bug-fix loops, independent or adversarial `read-only` code review, and parallel `--worktree` tasks.
- **Auto CLI discovery & inherited desktop config**: Finds `codex` from `--codex-bin`, `CODEX_BIN`, `PATH`, `/Applications/ChatGPT.app`, `/Applications/Codex.app`, or Homebrew, and inherits `~/.codex/config.toml` model and reasoning defaults.
- **Dual execution backends (`exec` & `app-server`)**: Defaults to zero-polling `codex exec` (with `--worktree` support), and optionally runs over `codex app-server --stdio` with a local atomic control channel for live mid-turn `status`, `steer`, and `interrupt`.
- **Structured JSON receipts & adversarial review**: Supports `--receipt review` / `--receipt task` (or custom `--output-schema`) to enforce strict JSON output saved to `receipt.json`, paired with dedicated standard and adversarial review workflows.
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
- [references/review.md](./references/review.md) — Progressive-disclosure reference for standard & adversarial `read-only` reviews and finding verification
- [references/worktree.md](./references/worktree.md) — Progressive-disclosure reference for `--worktree` guardrails and Tier 1 / Tier 2 multi-wave DAG orchestration
- [schemas/review-receipt.json](./schemas/review-receipt.json) — Strict JSON Schema for structured review receipts
- [schemas/task-receipt.json](./schemas/task-receipt.json) — Strict JSON Schema for structured coding/fix task receipts
- [GUIDE.md](./GUIDE.md) — Practical usage guide (scenarios, defaults, pitfalls, and terminal quick reference in Chinese)
- [scripts/codex_run.py](./scripts/codex_run.py) — Zero-polling Python wrapper supporting `exec` & `app-server` backends (`start`, `resume`, `watch`, `status`, `steer`, `interrupt`)
