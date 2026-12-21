"""`codex exec` / `resume` / `fork` command builder and process backend."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .common import (
    _terminate_process_group,
    _write_json_atomic,
    tail_text,
)
from .events import (
    extract_last_message_from_events,
    extract_thread_id,
    launch_watch_terminal,
)


def _append_common_model_args(cmd: list[str], args: argparse.Namespace) -> None:
    if args.model:
        cmd += ["-m", args.model]
    if args.effort:
        cmd += ["-c", f'model_reasoning_effort="{args.effort}"']


def _append_config_overrides(cmd: list[str], config_overrides: list[str] | None) -> None:
    for item in config_overrides or []:
        cmd += ["-c", item]


def build_command(
    args: argparse.Namespace,
    codex_bin: str,
    cwd: Path,
    report_path: Path,
    schema_path: Path | None = None,
    images: list[Path] | None = None,
    config_overrides: list[str] | None = None,
) -> list[str]:
    """Construct the `codex exec` / `resume` / `fork` / `app-server` command line.

    Note: `--worktree` is managed by the wrapper (`git worktree add --detach`) before launching
    either backend, so `cwd` already points to the isolated worktree directory and `--worktree`
    is intentionally not forwarded to Codex CLI.
    """
    profile = getattr(args, "profile", None)
    cfg_list = list(config_overrides if config_overrides is not None else (getattr(args, "config", []) or []))
    img_list = list(images or [])
    trust = bool(getattr(args, "trust", False))

    if args.backend == "app-server":
        cmd = [codex_bin]
        if profile:
            cmd += ["-p", profile]
        cmd += ["app-server"]
        _append_config_overrides(cmd, cfg_list)
        cmd += ["--stdio"]
        return cmd

    if args.action == "start":
        cmd = [codex_bin]
        if profile:
            cmd += ["-p", profile]
        cmd += ["exec", "-C", str(cwd)]
        for img in img_list:
            cmd += ["-i", str(img)]
        cmd += ["--json", "-o", str(report_path)]
        _append_common_model_args(cmd, args)
        if args.mode == "read-only":
            cmd += ["-s", "read-only", "-c", 'approval_policy="never"']
        elif args.mode == "workspace-write":
            cmd += ["-s", "workspace-write", "-c", 'approval_policy="never"']
        elif args.mode == "full-access":
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            raise ValueError(f"Unsupported mode: {args.mode}")
        _append_config_overrides(cmd, cfg_list)
        for extra_dir in getattr(args, "add_dir", []) or []:
            cmd += ["--add-dir", str(Path(extra_dir).expanduser().resolve())]
        if args.skip_git_repo_check:
            cmd += ["--skip-git-repo-check"]
        if trust:
            cmd += ["--trust"]
        if args.ephemeral:
            cmd += ["--ephemeral"]
        if schema_path is not None:
            cmd += ["--output-schema", str(schema_path)]
        cmd += ["-"]
        return cmd

    if args.action in ("resume", "fork"):
        cmd = [codex_bin]
        if profile:
            cmd += ["-p", profile]
        cmd += ["exec", args.action]
        for img in img_list:
            cmd += ["-i", str(img)]
        cmd += ["--json", "-o", str(report_path)]
        _append_common_model_args(cmd, args)
        if args.mode == "read-only":
            cmd += ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
        elif args.mode == "workspace-write":
            cmd += ["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"']
        elif args.mode == "full-access":
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            raise ValueError(f"Unsupported mode: {args.mode}")
        _append_config_overrides(cmd, cfg_list)
        if args.skip_git_repo_check:
            cmd += ["--skip-git-repo-check"]
        if trust:
            cmd += ["--trust"]
        if args.ephemeral:
            cmd += ["--ephemeral"]
        if schema_path is not None:
            cmd += ["--output-schema", str(schema_path)]
        cmd += [args.thread_id, "-"]
        return cmd

    raise ValueError(f"Unsupported action: {args.action}")


def run_exec_backend(
    args: argparse.Namespace,
    cmd: list[str],
    cwd: Path,
    prompt_text: str,
    run_dir: Path,
    events_path: Path,
    stderr_path: Path,
    report_path: Path,
    live_path: Path,
    *,
    live_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "thread_id": args.thread_id if args.action == "resume" else None,
        "source_thread_id": args.thread_id if args.action == "fork" else None,
        "turn_id": None,
        "events_count": 0,
        "usage": None,
        "error_events": [],
        "network_aborted": False,
        "steers_sent": 0,
        "interrupted": False,
        "watch_script": None,
        "exit_code": None,
        "timed_out": False,
        "idle_timed_out": False,
        "active_writer_locked": False,
        "status": "error",
        "report_text": "",
    }

    activity_lock = threading.Lock()
    start_mono = time.monotonic()
    last_activity = [start_mono]
    events_lock = threading.Lock()

    def touch_activity() -> None:
        with activity_lock:
            last_activity[0] = time.monotonic()

    def get_last_activity() -> float:
        with activity_lock:
            return last_activity[0]

    with stderr_path.open("wb") as stderr_f:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr_f,
            start_new_session=True,
        )
        assert proc.stdin is not None
        assert proc.stdout is not None

        live_payload: dict[str, Any] = {
            "pid": proc.pid,
            "wrapper_pid": os.getpid(),
            "action": args.action,
            "backend": "exec",
            "steerable": False,
            "control_dir": None,
            "mode": args.mode,
            "cwd": str(cwd),
            "thread_id": state["thread_id"],
            "started_at": time.time(),
            "started_at_iso": dt.datetime.now().isoformat(timespec="seconds"),
        }
        if live_extra:
            live_payload.update(live_extra)
        _write_json_atomic(live_path, live_payload)

        if args.watch_terminal:
            state["watch_script"] = launch_watch_terminal(run_dir, cwd)

        try:
            proc.stdin.write(prompt_text.encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            pass

        def consume_stdout() -> None:
            got_meaningful_event = False
            startup_reconnect_errors = 0
            with events_path.open("wb") as events_f:
                for raw_line in proc.stdout:  # type: ignore[union-attr]
                    touch_activity()
                    with events_lock:
                        events_f.write(raw_line)
                        events_f.flush()
                    state["events_count"] += 1
                    try:
                        obj = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not state["thread_id"]:
                        tid = extract_thread_id(obj)
                        if tid:
                            state["thread_id"] = tid
                            live_payload["thread_id"] = tid
                            _write_json_atomic(live_path, live_payload)
                    if isinstance(obj, dict):
                        if obj.get("usage") is not None:
                            state["usage"] = obj.get("usage")
                        etype = obj.get("type")
                        if etype in ("error", "turn.failed"):
                            state["error_events"].append(obj)
                        if etype == "turn.completed" or (
                            etype == "item.completed"
                            and isinstance(obj.get("item"), dict)
                            and obj["item"].get("type") != "error"
                        ):
                            got_meaningful_event = True
                        if not got_meaningful_event and etype == "error":
                            msg_lower = str(obj.get("message", "")).lower()
                            if any(
                                tok in msg_lower
                                for tok in ("reconnecting", "waiting for network", "connection failed")
                            ):
                                startup_reconnect_errors += 1
                                if startup_reconnect_errors >= 3 and not state["network_aborted"]:
                                    state["network_aborted"] = True
                                    try:
                                        os.killpg(proc.pid, signal.SIGTERM)
                                    except ProcessLookupError:
                                        pass

        reader = threading.Thread(target=consume_stdout, daemon=True)
        reader.start()

        timeout = float(args.timeout) if args.timeout and args.timeout > 0 else None
        idle_timeout = float(getattr(args, "idle_timeout", 0.0) or 0.0)
        last_stderr_size = 0

        if idle_timeout <= 0:
            try:
                exit_code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                state["timed_out"] = True
                exit_code = _terminate_process_group(proc, grace_seconds=10.0)
        else:
            exit_code = None
            while True:
                now = time.monotonic()
                try:
                    stderr_size = stderr_path.stat().st_size
                except OSError:
                    stderr_size = last_stderr_size
                if stderr_size > last_stderr_size:
                    last_stderr_size = stderr_size
                    touch_activity()

                remaining_wall: float | None = None
                if timeout is not None:
                    remaining_wall = timeout - (now - start_mono)
                    if remaining_wall <= 0:
                        state["timed_out"] = True
                        exit_code = _terminate_process_group(proc, grace_seconds=10.0)
                        break

                remaining_idle = idle_timeout - (now - get_last_activity())
                if remaining_idle <= 0:
                    state["idle_timed_out"] = True
                    state["timed_out"] = True
                    exit_code = _terminate_process_group(proc, grace_seconds=10.0)
                    break

                slice_sec = min(0.2, remaining_idle)
                if remaining_wall is not None:
                    slice_sec = min(slice_sec, remaining_wall)
                try:
                    exit_code = proc.wait(timeout=max(0.02, slice_sec))
                    break
                except subprocess.TimeoutExpired:
                    continue

        reader.join(timeout=5)
        if state["idle_timed_out"]:
            try:
                with events_path.open("ab") as ef:
                    ev = {
                        "type": "worker.idle_timeout",
                        "idle_timeout_seconds": idle_timeout,
                        "thread_id": state["thread_id"],
                    }
                    ef.write((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8"))
            except OSError:
                pass
        state["exit_code"] = exit_code

    err_tail = tail_text(stderr_path)
    combined_err = (err_tail + "\n" + json.dumps(state["error_events"], ensure_ascii=False)).lower()
    active_writer_locked = "already has an active writer" in combined_err
    state["active_writer_locked"] = active_writer_locked

    if state["network_aborted"]:
        state["status"] = "network_error"
        state["exit_code"] = 3
    elif state["idle_timed_out"]:
        state["status"] = "idle_timeout"
        state["exit_code"] = 1
    elif state["timed_out"]:
        state["status"] = "timeout"
        state["exit_code"] = 1
    elif state["exit_code"] == 0:
        state["status"] = "ok"
    elif active_writer_locked:
        state["status"] = "locked_by_desktop"
        state["exit_code"] = 4
    else:
        state["status"] = "error"

    report_text = ""
    if report_path.exists():
        report_text = report_path.read_text(encoding="utf-8", errors="replace").strip()
    if not report_text:
        fallback = extract_last_message_from_events(events_path)
        if fallback:
            report_text = fallback
            report_path.write_text(report_text + "\n", encoding="utf-8")
    state["report_text"] = report_text
    return state
