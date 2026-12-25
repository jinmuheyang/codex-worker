#!/usr/bin/env python3
"""Zero-polling CLI entrypoint around local OpenAI Codex CLI for Antigravity.

Implementation modules live under `scripts/codex_pair/`:
- `common.py`: constants, atomic I/O, CLI discovery, input validation
- `config.py`: TOML parsing (Python 3.9+ fallback) and HTTPS preflight
- `receipts.py`: Draft-07 JSON Schema validation and review grounding pre-checks
- `git_ops.py`: wrapper-managed Git worktrees, automatic diff summaries, worktree audit
- `events.py`: event extraction, terminal formatting, and zero-token `watch`
- `exec_backend.py`: `codex exec` / `resume` / `fork` command builder and backend
- `app_server.py`: `codex app-server --stdio` JSON-RPC v2 backend and control channel
- `runner.py`: top-level `start` / `resume` / `fork` orchestration
- `ops.py`: `status` / `steer` / `interrupt` / `runs` / `worktrees` / `prune`
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from codex_pair.common import (  # noqa: E402
    CANDIDATE_CODEX_BINS,
    DEFAULT_BACKEND,
    DEFAULT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_MAX_INLINE_BYTES,
    DEFAULT_MODE,
    DEFAULT_RUNS_ROOT,
    DEFAULT_TIMEOUT_SECONDS,
    DEFAULT_WORKTREES_ROOT,
    RECEIPT_PRESETS,
    SCHEMAS_DIR,
    SKILL_ROOT,
    _read_json_safe,
    find_codex_bin,
    find_latest_run_dir,
    load_prompt,
    resolve_images,
    truncate_utf8_bytes,
    validate_config_overrides,
)
from codex_pair.config import (  # noqa: E402
    parse_toml_text,
    preflight_network_check,
    resolve_preflight_targets,
)
from codex_pair.events import (  # noqa: E402
    extract_last_message_from_events,
    extract_thread_id,
    format_event_line,
    run_watch,
)
from codex_pair.exec_backend import build_command  # noqa: E402
from codex_pair.git_ops import (  # noqa: E402
    collect_git_diff_summary,
    create_managed_worktree,
    detect_created_worktree,
    inspect_tracked_worktrees,
    remove_managed_worktree,
)
from codex_pair.ops import (  # noqa: E402
    collect_run_summary,
    run_interrupt,
    run_prune,
    run_runs,
    run_status,
    run_steer,
    run_worktrees,
)
from codex_pair.receipts import (  # noqa: E402
    extract_receipt_json,
    ground_review_receipt,
    resolve_output_schema,
    validate_json_schema,
)
from codex_pair.runner import run_codex  # noqa: E402

__all__ = [
    "CANDIDATE_CODEX_BINS",
    "DEFAULT_BACKEND",
    "DEFAULT_IDLE_TIMEOUT_SECONDS",
    "DEFAULT_MAX_INLINE_BYTES",
    "DEFAULT_MODE",
    "DEFAULT_RUNS_ROOT",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_WORKTREES_ROOT",
    "RECEIPT_PRESETS",
    "SCHEMAS_DIR",
    "SKILL_ROOT",
    "_read_json_safe",
    "build_command",
    "collect_git_diff_summary",
    "collect_run_summary",
    "create_managed_worktree",
    "detect_created_worktree",
    "extract_last_message_from_events",
    "extract_receipt_json",
    "extract_thread_id",
    "find_codex_bin",
    "find_latest_run_dir",
    "format_event_line",
    "ground_review_receipt",
    "inspect_tracked_worktrees",
    "load_prompt",
    "main",
    "parse_args",
    "parse_toml_text",
    "preflight_network_check",
    "remove_managed_worktree",
    "resolve_images",
    "resolve_output_schema",
    "resolve_preflight_targets",
    "run_codex",
    "run_interrupt",
    "run_prune",
    "run_runs",
    "run_status",
    "run_steer",
    "run_watch",
    "run_worktrees",
    "truncate_utf8_bytes",
    "validate_config_overrides",
    "validate_json_schema",
]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run local Codex CLI non-interactively with zero polling.")
    subparsers = parser.add_subparsers(dest="action", required=True)

    def add_common(sub: argparse.ArgumentParser, *, allow_worktree: bool) -> None:
        sub.add_argument("--cwd", default=os.getcwd(), help="Project root working directory for Codex.")
        sub.add_argument("--prompt", default=None, help="Prompt string (or '-' for stdin).")
        sub.add_argument("--prompt-file", default=None, help="Path to UTF-8 markdown/text file containing prompt.")
        sub.add_argument(
            "--backend",
            choices=("exec", "app-server"),
            default=DEFAULT_BACKEND,
            help=(
                "'exec' (default) uses `codex exec`; "
                "'app-server' uses `codex app-server --stdio` for live mid-turn status/steer/interrupt."
            ),
        )
        sub.add_argument(
            "--mode",
            choices=("workspace-write", "read-only", "full-access"),
            default=DEFAULT_MODE,
            help=(
                "'workspace-write' (default) restricts writes to workspace; "
                "'read-only' enforces read-only sandbox; "
                "'full-access' bypasses approvals and sandbox (use only when explicitly needed)."
            ),
        )
        sub.add_argument(
            "--model",
            default=None,
            help="Codex model slug (defaults to ~/.codex/config.toml).",
        )
        sub.add_argument(
            "--effort",
            default=None,
            help="Reasoning effort (defaults to ~/.codex/config.toml).",
        )
        sub.add_argument(
            "--profile",
            default=None,
            help="Codex config profile name (-p <profile>, loads $CODEX_HOME/<name>.config.toml or [profiles.<name>]).",
        )
        sub.add_argument(
            "-c",
            "--config",
            action="append",
            default=[],
            help="Override a Codex config key=value (repeatable, passed through as -c key=value).",
        )
        sub.add_argument(
            "-i",
            "--image",
            action="append",
            default=[],
            help="Attach local image file(s) to the prompt (repeatable; supported by exec & app-server).",
        )
        sub.add_argument(
            "--codex-bin",
            default=None,
            help="Explicit path to codex CLI binary (defaults to PATH / ChatGPT.app bundle discovery).",
        )
        if allow_worktree:
            sub.add_argument(
                "--worktree",
                action="store_true",
                help="Run Codex in a new wrapper-managed detached Git worktree (supported by both exec & app-server).",
            )
            sub.add_argument(
                "--worktrees-root",
                default=str(DEFAULT_WORKTREES_ROOT),
                help=f"Root directory for wrapper-managed worktrees (default: {DEFAULT_WORKTREES_ROOT}).",
            )
        else:
            sub.add_argument(
                "--worktree",
                action="store_true",
                help=argparse.SUPPRESS,
            )
            sub.add_argument(
                "--worktrees-root",
                default=str(DEFAULT_WORKTREES_ROOT),
                help=argparse.SUPPRESS,
            )
        sub.add_argument(
            "--skip-git-repo-check",
            action="store_true",
            help="Allow running Codex outside a Git repository.",
        )
        sub.add_argument(
            "--trust",
            action="store_true",
            help="Opt-in: pass --trust to `codex exec` to persist project trust for project-local .codex config/MCP.",
        )
        sub.add_argument(
            "--ephemeral",
            action="store_true",
            help="Run without persisting Codex session files to disk.",
        )
        sub.add_argument(
            "--receipt",
            choices=tuple(sorted(RECEIPT_PRESETS.keys())),
            default=None,
            help="Use a bundled structured JSON receipt schema ('review' or 'task') and save validated receipt.json.",
        )
        sub.add_argument(
            "--output-schema",
            default=None,
            help="Path to a custom JSON Schema file for structured final output (validated and saved as receipt.json).",
        )
        sub.add_argument(
            "--dry-run",
            action="store_true",
            help="Print resolved binary and command without executing or creating run directories/worktrees.",
        )
        sub.add_argument(
            "--no-preflight",
            action="store_true",
            help="Skip preflight HTTPS network check before launching codex.",
        )
        sub.add_argument(
            "--watch-terminal",
            action="store_true",
            help="Auto-open macOS Terminal to watch live progress (disabled by default).",
        )
        sub.add_argument(
            "--timeout",
            type=int,
            default=DEFAULT_TIMEOUT_SECONDS,
            help=f"Wall-clock timeout in seconds (0 = unlimited; default: {DEFAULT_TIMEOUT_SECONDS}).",
        )
        sub.add_argument(
            "--idle-timeout",
            type=float,
            default=DEFAULT_IDLE_TIMEOUT_SECONDS,
            help="Abort if no events or stderr output arrive for N seconds (0 = disabled; default: 0).",
        )
        sub.add_argument("--run-dir", default=None, help="Directory to store run logs and report.")
        sub.add_argument(
            "--max-inline-bytes",
            type=int,
            default=DEFAULT_MAX_INLINE_BYTES,
            help=f"Safety cap for stdout report bytes (0 = no cap; default: {DEFAULT_MAX_INLINE_BYTES}).",
        )

    p_start = subparsers.add_parser("start", help="Start a new Codex session.")
    add_common(p_start, allow_worktree=True)
    p_start.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional writable directory alongside primary workspace (repeatable; start only).",
    )

    p_resume = subparsers.add_parser("resume", help="Resume an existing Codex session by thread_id.")
    add_common(p_resume, allow_worktree=False)
    p_resume.add_argument("--thread-id", required=True, help="Codex thread/session UUID to resume.")

    p_fork = subparsers.add_parser("fork", help="Fork an existing Codex session into a new thread.")
    add_common(p_fork, allow_worktree=True)
    p_fork.add_argument("--thread-id", required=True, help="Source Codex thread/session UUID to fork from.")

    p_watch = subparsers.add_parser("watch", help="Watch real-time Codex run progress in terminal (0 token cost).")
    p_watch.add_argument(
        "--run-dir",
        default=None,
        help="Specific run directory to watch (defaults to latest under --runs-root).",
    )
    p_watch.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_watch.add_argument(
        "--no-follow",
        action="store_true",
        help="Replay existing events and exit immediately without tailing.",
    )
    p_watch.add_argument(
        "--heartbeat",
        type=int,
        default=15,
        help="Seconds between idle heartbeat lines while running (0 disables; default: 15).",
    )

    p_status = subparsers.add_parser("status", help="Inspect compact status of a running or completed run.")
    p_status.add_argument("--run-dir", default=None, help="Specific run directory (defaults to latest).")
    p_status.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_status.add_argument("--json", action="store_true", help="Output status as JSON.")

    p_steer = subparsers.add_parser(
        "steer",
        help="Inject mid-turn steering instructions into a running --backend app-server session.",
    )
    p_steer.add_argument("--run-dir", default=None, help="Target run directory (defaults to latest steerable run).")
    p_steer.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_steer.add_argument("--message", default=None, help="Steering instruction text (or '-' for stdin).")
    p_steer.add_argument("--message-file", default=None, help="Path to UTF-8 file containing steering instruction.")
    p_steer.add_argument(
        "-i",
        "--image",
        action="append",
        default=[],
        help="Attach local image file(s) to the steering message (repeatable).",
    )

    p_interrupt = subparsers.add_parser(
        "interrupt",
        help="Gracefully interrupt a running --backend app-server turn while preserving thread and logs.",
    )
    p_interrupt.add_argument(
        "--run-dir",
        default=None,
        help="Target run directory (defaults to latest steerable run).",
    )
    p_interrupt.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )

    p_runs = subparsers.add_parser("runs", help="List active and recent codex-pair runs.")
    p_runs.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_runs.add_argument("--limit", type=int, default=20, help="Maximum runs to display (0 = all; default: 20).")
    p_runs.add_argument("--active", action="store_true", help="Show only currently running sessions.")
    p_runs.add_argument("--json", action="store_true", help="Output run list as JSON.")

    p_worktrees = subparsers.add_parser("worktrees", help="Audit tracked Git worktrees across runs.")
    p_worktrees.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_worktrees.add_argument(
        "--existing-only",
        action="store_true",
        help="Show only worktrees that still exist on disk or remain registered in Git.",
    )
    p_worktrees.add_argument(
        "--dirty-only",
        action="store_true",
        help="Show only worktrees with uncommitted changes or HEAD movement.",
    )
    p_worktrees.add_argument("--json", action="store_true", help="Output worktree audit as JSON.")

    p_prune = subparsers.add_parser("prune", help="Delete old finished/orphaned run archive directories.")
    p_prune.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-pair runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_prune.add_argument("--days", type=float, default=14.0, help="Remove finished runs older than N days (default: 14).")
    p_prune.add_argument("--keep", type=int, default=20, help="Always keep at least the N newest runs (default: 20).")
    p_prune.add_argument("--dry-run", action="store_true", help="Preview runs to prune without deleting.")

    return parser.parse_args(argv)


def _configure_stdio_utf8() -> None:
    """Prevent UnicodeEncodeError/UnicodeDecodeError on legacy Windows pipe codepages (e.g. cp936/cp1252)."""
    if sys.platform != "win32":
        return
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main(argv: list[str]) -> int:
    _configure_stdio_utf8()
    try:
        args = parse_args(argv)
        if args.action == "watch":
            return run_watch(args)
        if args.action == "status":
            return run_status(args)
        if args.action == "steer":
            return run_steer(args)
        if args.action == "interrupt":
            return run_interrupt(args)
        if args.action == "runs":
            return run_runs(args)
        if args.action == "worktrees":
            return run_worktrees(args)
        if args.action == "prune":
            return run_prune(args)
        return run_codex(args)
    except Exception as exc:
        print(f"codex_run.py error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
