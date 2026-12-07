# codex-worker

Antigravity global skill for selectively orchestrating local OpenAI Codex CLI (`codex exec` / `resume` / `fork` and `app-server`) with zero polling, `--worktree` isolation, and two-tier multi-wave workflows.

## Highlights

- **Quota-aware role split**: Antigravity acts as Lead Architect, Primary Implementer, Explorer, Merger & Reviewer; Codex CLI is selectively dispatched for well-specified heavy coding/migrations, test-guarded bug-fix loops, independent or adversarial `read-only` code review, and parallel `--worktree` tasks.
- **Auto CLI discovery & flexible config**: Finds `codex` from `--codex-bin`, `CODEX_BIN`, `PATH`, `/Applications/ChatGPT.app`, `/Applications/Codex.app`, or Homebrew; inherits `~/.codex/config.toml` defaults while supporting `--model`, `--effort`, `--profile`, repeatable `-c/--config` overrides (with profile/override-aware network preflight), and multimodal `--image` attachments.
- **Dual execution backends (`exec` & `app-server`) + `fork`**: Defaults to zero-polling `codex exec` (`start` / `resume` / `fork`, with `--worktree` support and automatic `worktree_path`/`base_head` capture), and optionally runs over `codex app-server --stdio` with a local atomic control channel for live mid-turn `status`, `steer` (with optional `--image`), and `interrupt`.
- **Schema-validated JSON receipts & adversarial review**: Supports `--receipt review` / `--receipt task` (or custom `--output-schema`) with stdlib JSON Schema validation (`receipt_valid` + `receipt_errors`), paired with standard and adversarial review workflows (including per-finding `confidence` and `end_line`).
- **Quiet, lock-safe & observable**: Keeps `watch` terminal popups opt-in (`--watch-terminal`), exposes `runs` and `prune` for managing concurrent/archived runs, and detects desktop `active writer` lock collisions (`exit code 4`) during `resume` loops.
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

Verify CLI discovery and flags with a dry run, and run the offline unit test suite:

```bash
~/.gemini/config/skills/codex-worker/scripts/codex_run.py start --cwd /tmp --dry-run
python3 -m unittest discover -s ~/.gemini/config/skills/codex-worker/tests -v
```

## Repository Structure

- [SKILL.md](./SKILL.md) — Core skill definition, dispatch gate, thread isolation, and zero-polling workflow
- [references/review.md](./references/review.md) — Progressive-disclosure reference for standard & adversarial `read-only` reviews and finding verification
- [references/worktree.md](./references/worktree.md) — Progressive-disclosure reference for `--worktree` guardrails and Tier 1 / Tier 2 multi-wave DAG orchestration
- [schemas/review-receipt.json](./schemas/review-receipt.json) — Strict JSON Schema for structured review receipts (with `confidence` and `end_line`)
- [schemas/task-receipt.json](./schemas/task-receipt.json) — Strict JSON Schema for structured coding/fix task receipts
- [GUIDE.md](./GUIDE.md) — Practical usage guide (scenarios, defaults, pitfalls, and terminal quick reference in Chinese)
- [scripts/codex_run.py](./scripts/codex_run.py) — Zero-polling executable Python wrapper supporting `exec` & `app-server` backends (`start`, `resume`, `fork`, `watch`, `status`, `steer`, `interrupt`, `runs`, `prune`)
- [tests/test_codex_run.py](./tests/test_codex_run.py) — Stdlib-only offline regression test suite for `codex_run.py` and bundled receipt schemas
