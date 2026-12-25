"""Top-level `start` / `resume` / `fork` run orchestration."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .app_server import run_app_server_backend
from .common import (
    DEFAULT_RUNS_ROOT,
    DEFAULT_WORKTREES_ROOT,
    _format_command_for_display,
    _write_json_atomic,
    find_codex_bin,
    load_prompt,
    resolve_images,
    tail_text,
    truncate_utf8_bytes,
    validate_config_overrides,
)
from .config import preflight_network_check
from .exec_backend import build_command, run_exec_backend
from .git_ops import (
    collect_git_diff_summary,
    create_managed_worktree,
    git_repo_root,
    git_rev_parse_head,
    remove_managed_worktree,
)
from .receipts import (
    extract_receipt_json,
    ground_review_receipt,
    resolve_output_schema,
    validate_json_schema,
)


def _validate_run_args(args: argparse.Namespace, cwd: Path) -> None:
    if args.action == "resume" and args.worktree:
        raise ValueError(
            "--worktree cannot be used with `resume`. "
            "To continue inside an existing worktree, omit --worktree and pass --cwd <existing_worktree_path>."
        )
    if getattr(args, "trust", False) and args.backend == "app-server":
        raise ValueError("--trust is only supported with --backend exec.")
    if args.timeout is not None and args.timeout < 0:
        raise ValueError("--timeout must be >= 0.")
    idle_timeout = float(getattr(args, "idle_timeout", 0.0) or 0.0)
    if idle_timeout < 0:
        raise ValueError("--idle-timeout must be >= 0.")
    if args.worktree:
        repo_root = git_repo_root(cwd)
        if repo_root is None:
            raise ValueError(f"--worktree requires --cwd to be inside a Git repository: {cwd}")
        if not git_rev_parse_head(repo_root):
            raise ValueError(f"--worktree requires at least one commit (HEAD) in Git repository: {repo_root}")


def run_codex(args: argparse.Namespace) -> int:
    codex_bin = find_codex_bin(args.codex_bin)
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise FileNotFoundError(f"Target working directory does not exist: {cwd}")

    _validate_run_args(args, cwd)

    schema_path, schema_obj = resolve_output_schema(args.output_schema, args.receipt)
    images = resolve_images(getattr(args, "image", None))
    config_overrides = validate_config_overrides(getattr(args, "config", None))
    profile = getattr(args, "profile", None)
    trust = bool(getattr(args, "trust", False))
    idle_timeout = float(getattr(args, "idle_timeout", 0.0) or 0.0)
    worktrees_root = Path(getattr(args, "worktrees_root", None) or DEFAULT_WORKTREES_ROOT).expanduser().resolve()

    prompt_text = load_prompt(
        args.prompt,
        args.prompt_file,
        allow_empty_dry_run=args.dry_run,
    ).strip()
    if not prompt_text and not args.dry_run:
        raise ValueError("Prompt text is empty.")

    model_label = args.model or "default (~/.codex/config.toml)"
    effort_label = args.effort or "default"

    if args.dry_run:
        placeholder_report = (
            Path(args.run_dir).expanduser().resolve() / "report.md"
            if args.run_dir
            else (DEFAULT_RUNS_ROOT / "<timestamp>-<job_id>" / "report.md")
        )
        planned_cwd = cwd
        planned_wt: str | None = None
        if args.worktree:
            repo_root = git_repo_root(cwd)
            repo_name = repo_root.name if repo_root else cwd.name
            planned_wt = str(worktrees_root / "<timestamp>-<job_id>" / repo_name)
            planned_cwd = Path(planned_wt)
        cmd = build_command(
            args,
            codex_bin,
            planned_cwd,
            placeholder_report,
            schema_path,
            images=images,
            config_overrides=config_overrides,
        )
        print("=== CODEX DRY RUN ===")
        print(f"codex_bin: {codex_bin}")
        print(f"action: {args.action}")
        print(f"backend: {args.backend}")
        print(f"cwd: {cwd}")
        if args.action == "fork":
            print(f"source_thread_id: {args.thread_id}")
        print(f"mode: {args.mode}")
        print(f"model: {model_label}")
        print(f"effort: {effort_label}")
        if profile:
            print(f"profile: {profile}")
        if config_overrides:
            print(f"config: {', '.join(config_overrides)}")
        if images:
            print(f"images: {', '.join(str(p) for p in images)}")
        if args.worktree:
            print(f"worktree: enabled (wrapper-managed: {planned_wt})")
        if trust:
            print("trust: enabled")
        if idle_timeout > 0:
            print(f"idle_timeout: {idle_timeout:g}s")
        if schema_path is not None:
            print(f"output_schema: {schema_path}")
        print(f"preflight: {'disabled' if args.no_preflight else 'enabled'}")
        print(f"watch_terminal: {'enabled (Terminal.app)' if args.watch_terminal else 'disabled'}")
        print(f"command: {_format_command_for_display(cmd)}")
        return 0

    if not args.no_preflight:
        ok, detail = preflight_network_check(profile=profile, config_overrides=config_overrides)
        if not ok:
            print(
                f"codex_run.py preflight failed: {detail}. "
                "Aborting before launching codex to prevent orphan threads or duplicate prompts. "
                "Use --no-preflight to bypass.",
                file=sys.stderr,
            )
            return 3

    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    job_id = uuid.uuid4().hex[:8]
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else (DEFAULT_RUNS_ROOT / f"{ts}-{job_id}")
    )
    run_dir.mkdir(parents=True, exist_ok=True)

    prompt_path = run_dir / "prompt.md"
    events_path = run_dir / "events.jsonl"
    stderr_path = run_dir / "stderr.log"
    report_path = run_dir / "report.md"
    receipt_path = run_dir / "receipt.json"
    meta_path = run_dir / "meta.json"
    live_path = run_dir / "live.json"

    prompt_path.write_text(prompt_text + "\n", encoding="utf-8")

    worktree_path: str | None = None
    worktree_repo_root: str | None = None
    worktree_head: str | None = None
    worktree_managed = False
    worktree_cleaned = False
    pre_head: str | None = None
    effective_cwd = cwd

    if args.worktree:
        wt_info = create_managed_worktree(cwd, worktrees_root, run_dir.name)
        worktree_path = wt_info["worktree_path"]
        worktree_repo_root = wt_info["repo_root"]
        worktree_head = wt_info["worktree_head"]
        pre_head = wt_info["base_head"]
        effective_cwd = Path(wt_info["effective_cwd"])
        worktree_managed = True
    else:
        pre_head = git_rev_parse_head(cwd)

    live_extra: dict[str, Any] = {
        "worktree": bool(args.worktree),
        "worktree_managed": worktree_managed,
        "worktree_path": worktree_path,
        "worktree_repo_root": worktree_repo_root,
        "base_head": pre_head,
    }

    cmd = build_command(
        args,
        codex_bin,
        effective_cwd,
        report_path,
        schema_path,
        images=images,
        config_overrides=config_overrides,
    )
    display_cmd = _format_command_for_display(cmd)
    start_time = time.monotonic()

    if args.backend == "app-server":
        state = run_app_server_backend(
            args=args,
            cmd=cmd,
            cwd=effective_cwd,
            prompt_text=prompt_text,
            run_dir=run_dir,
            job_id=job_id,
            events_path=events_path,
            stderr_path=stderr_path,
            report_path=report_path,
            live_path=live_path,
            schema_obj=schema_obj,
            images=images,
            live_extra=live_extra,
        )
    else:
        state = run_exec_backend(
            args=args,
            cmd=cmd,
            cwd=effective_cwd,
            prompt_text=prompt_text,
            run_dir=run_dir,
            events_path=events_path,
            stderr_path=stderr_path,
            report_path=report_path,
            live_path=live_path,
            live_extra=live_extra,
        )

    elapsed = round(time.monotonic() - start_time, 2)
    status = state["status"]
    exit_code = state["exit_code"]
    report_text = state["report_text"]
    err_tail = tail_text(stderr_path)

    diff_summary: dict[str, Any] | None = None
    if args.mode != "read-only" or args.worktree:
        diff_target = Path(worktree_path) if worktree_path else effective_cwd
        diff_summary = collect_git_diff_summary(diff_target, base_head=pre_head)

    # Auto-clean an unused, completely clean managed worktree on immediate startup failure
    if (
        worktree_managed
        and worktree_repo_root
        and worktree_path
        and status in ("network_error", "locked_by_desktop")
        and (diff_summary is None or (not diff_summary["dirty"] and not diff_summary["head_changed"]))
    ):
        worktree_cleaned = remove_managed_worktree(worktree_repo_root, worktree_path)

    receipt_valid: bool | None = None
    receipt_errors: list[str] = []
    saved_receipt_path: str | None = None
    grounding: dict[str, Any] | None = None
    if schema_path is not None and schema_obj is not None:
        parsed = extract_receipt_json(report_text)
        if parsed is None:
            receipt_valid = False
            receipt_errors = ["Could not parse JSON from final report."]
        else:
            receipt_errors = validate_json_schema(parsed, schema_obj)
            if not receipt_errors:
                receipt_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                receipt_valid = True
                saved_receipt_path = str(receipt_path)
                grounding = ground_review_receipt(parsed, effective_cwd)
            else:
                receipt_valid = False

    meta = {
        "action": args.action,
        "backend": args.backend,
        "status": status,
        "exit_code": exit_code,
        "timed_out": state["timed_out"],
        "idle_timed_out": state.get("idle_timed_out", False),
        "idle_timeout_seconds": idle_timeout if idle_timeout > 0 else None,
        "interrupted": state["interrupted"],
        "network_aborted": state["network_aborted"],
        "active_writer_locked": state["active_writer_locked"],
        "codex_bin": codex_bin,
        "mode": args.mode,
        "model": args.model,
        "effort": args.effort,
        "profile": profile,
        "trust": trust,
        "config": config_overrides,
        "images": [str(p) for p in images],
        "cwd": str(cwd),
        "effective_cwd": str(effective_cwd),
        "worktree": bool(args.worktree),
        "worktree_managed": worktree_managed,
        "worktree_cleaned": worktree_cleaned,
        "worktree_repo_root": worktree_repo_root,
        "worktree_path": worktree_path,
        "worktree_head": worktree_head,
        "base_head": pre_head,
        "source_thread_id": state.get("source_thread_id"),
        "thread_id": state["thread_id"],
        "turn_id": state.get("turn_id"),
        "steers_sent": state.get("steers_sent", 0),
        "watch_script": str(state["watch_script"]) if state.get("watch_script") else None,
        "elapsed_seconds": elapsed,
        "events_count": state["events_count"],
        "usage": state["usage"],
        "output_schema": str(schema_path) if schema_path else None,
        "receipt_valid": receipt_valid,
        "receipt_errors": receipt_errors,
        "receipt_path": saved_receipt_path,
        "grounding": grounding,
        "diff_summary": diff_summary,
        "command": display_cmd,
        "run_dir": str(run_dir),
        "prompt_path": str(prompt_path),
        "report_path": str(report_path),
        "events_path": str(events_path),
        "stderr_path": str(stderr_path),
        "report_bytes": len(report_text.encode("utf-8")),
    }
    _write_json_atomic(meta_path, meta)

    print("=== CODEX RUN COMPLETE ===")
    print(f"status: {status} (exit_code={exit_code})")
    if state["active_writer_locked"]:
        print(
            "hint: Thread is currently open/locked by ChatGPT/Codex desktop app (active writer). "
            "Switch away from or close this thread in the desktop app, then retry resume."
        )
    if state.get("idle_timed_out"):
        print(
            f"hint: No events or stderr output received for {idle_timeout:g}s (idle timeout). "
            "Thread and logs are preserved; inspect stderr/events or resume if needed."
        )
    print(f"action: {args.action}")
    print(f"backend: {args.backend}")
    print(f"codex_bin: {codex_bin}")
    print(f"mode: {args.mode}")
    print(f"model: {model_label} (effort={effort_label})")
    if profile:
        print(f"profile: {profile}")
    if trust:
        print("trust: enabled")
    if config_overrides:
        print(f"config: {', '.join(config_overrides)}")
    if images:
        print(f"images: {', '.join(str(p) for p in images)}")
    print(f"cwd: {cwd}")
    if worktree_path:
        wt_suffix = " (cleaned: startup failure with no changes)" if worktree_cleaned else ""
        print(f"worktree_path: {worktree_path}{wt_suffix}")
    if pre_head:
        print(f"base_head: {pre_head}")
    if state.get("source_thread_id"):
        print(f"source_thread_id: {state['source_thread_id']}")
    print(f"thread_id: {state['thread_id'] or 'unknown'}")
    if state.get("turn_id"):
        print(f"turn_id: {state['turn_id']}")
    if state.get("steers_sent"):
        print(f"steers_sent: {state['steers_sent']}")
    print(f"elapsed_seconds: {elapsed}")
    print(f"events_count: {state['events_count']}")
    if state["usage"]:
        print(f"usage: {json.dumps(state['usage'], ensure_ascii=False)}")
    if schema_path is not None:
        print(f"output_schema: {schema_path} (receipt_valid={receipt_valid})")
    if receipt_errors:
        preview_errs = "; ".join(receipt_errors[:5])
        suffix = f" (+{len(receipt_errors) - 5} more)" if len(receipt_errors) > 5 else ""
        print(f"receipt_errors: {preview_errs}{suffix}")
    if saved_receipt_path:
        print(f"receipt_path: {saved_receipt_path}")
    if grounding is not None:
        g_warns = grounding["warnings"]
        if g_warns:
            preview_g = "; ".join(g_warns[:5])
            suffix = f" (+{len(g_warns) - 5} more)" if len(g_warns) > 5 else ""
            print(f"grounding_warnings ({len(g_warns)}): {preview_g}{suffix}")
        else:
            del_note = f", {grounding['deleted_in_tree']} deleted-at-HEAD" if grounding["deleted_in_tree"] else ""
            print(f"grounding_check: passed ({grounding['checked_findings']} finding(s){del_note})")
    print(f"command: {display_cmd}")
    print(f"run_dir: {run_dir}")
    print(f"prompt_path: {prompt_path}")
    print(f"report_path: {report_path}")
    print(f"events_path: {events_path}")
    print(f"stderr_path: {stderr_path}")

    if diff_summary is not None and (diff_summary["dirty"] or diff_summary["head_changed"] or args.worktree):
        print("")
        print("=== GIT DIFF SUMMARY ===")
        print(
            f"dirty: {diff_summary['dirty']} "
            f"(tracked={diff_summary['tracked_count']}, untracked={diff_summary['untracked_count']}, "
            f"head_changed={diff_summary['head_changed']})"
        )
        if diff_summary["head_changed"]:
            print(f"head: {pre_head} -> {diff_summary['head']}")
        if diff_summary["status_lines"]:
            for sline in diff_summary["status_lines"]:
                print(f"  {sline}")
            if diff_summary["status_truncated"]:
                print(f"  ... (+{diff_summary['status_truncated']} more files)")
        if diff_summary["diff_stat"]:
            print(diff_summary["diff_stat"])
        if diff_summary["commit_stat"]:
            print("[committed vs base_head]")
            print(diff_summary["commit_stat"])

    print("")
    print("=== CODEX REPORT ===")
    if report_text:
        report_bytes = len(report_text.encode("utf-8"))
        if args.max_inline_bytes > 0 and report_bytes > args.max_inline_bytes:
            preview = truncate_utf8_bytes(report_text, args.max_inline_bytes)
            print(preview)
            print(
                f"\n...[report exceeded {args.max_inline_bytes} bytes ({report_bytes} bytes total); "
                f"read full report at {report_path}]..."
            )
        else:
            print(report_text)
    else:
        print("(No final report text was captured.)")

    if status != "ok":
        if err_tail:
            print("")
            print("=== STDERR TAIL ===")
            print(err_tail)
        if state["error_events"]:
            print("")
            print("=== ERROR EVENTS ===")
            print(json.dumps(state["error_events"][-3:], ensure_ascii=False, indent=2))

    if status == "ok":
        return 0
    if status == "network_error":
        return 3
    if status == "locked_by_desktop":
        return 4
    if status == "interrupted":
        return 5
    if status in ("timeout", "idle_timeout"):
        return 1
    return exit_code if isinstance(exit_code, int) and 0 < exit_code <= 255 else 1
