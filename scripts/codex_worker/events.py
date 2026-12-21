"""Event extraction, human-readable terminal formatting, and live zero-token `watch`."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .common import (
    SCRIPT_ENTRYPOINT,
    _one_line,
    _pid_alive,
    _read_json_safe,
    find_latest_run_dir,
)


def extract_thread_id(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("thread_id", "threadId", "session_id", "sessionId", "conversation_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("thread", "session", "payload", "data", "params", "result"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            if nested_key == "thread":
                tid = nested.get("id")
                if isinstance(tid, str) and tid.strip():
                    return tid.strip()
            found = extract_thread_id(nested)
            if found:
                return found
    return None


def extract_last_message_from_events(events_path: Path) -> str:
    last_msg = ""
    if not events_path.exists():
        return last_msg
    with events_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            # exec JSONL events
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") in ("agent_message", "agentMessage", "message"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    last_msg = text.strip()
            for key in ("last_agent_message", "message", "text"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip() and obj.get("type") in (
                    "agent_message",
                    "task_complete",
                    "item.completed",
                ):
                    last_msg = val.strip()

            # app-server JSON-RPC notifications
            method = obj.get("method")
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
            if method == "item/completed":
                pitem = params.get("item")
                if isinstance(pitem, dict) and pitem.get("type") in ("agentMessage", "agent_message"):
                    text = pitem.get("text")
                    if isinstance(text, str) and text.strip():
                        last_msg = text.strip()
            elif method == "turn/completed":
                turn = params.get("turn")
                if isinstance(turn, dict) and isinstance(turn.get("items"), list):
                    for titem in turn["items"]:
                        if isinstance(titem, dict) and titem.get("type") in ("agentMessage", "agent_message"):
                            text = titem.get("text")
                            if isinstance(text, str) and text.strip():
                                last_msg = text.strip()
    return last_msg


def normalize_usage_totals(usage: Any) -> dict[str, int] | None:
    """Normalize exec or app-server usage payloads into {input, cached, output} ints."""
    if not isinstance(usage, dict):
        return None
    src = usage.get("total") if isinstance(usage.get("total"), dict) else usage
    in_t = src.get("input_tokens") if "input_tokens" in src else src.get("inputTokens")
    cached_t = src.get("cached_input_tokens") if "cached_input_tokens" in src else src.get("cachedInputTokens")
    out_t = src.get("output_tokens") if "output_tokens" in src else src.get("outputTokens")
    result: dict[str, int] = {}
    if isinstance(in_t, int) and not isinstance(in_t, bool):
        result["input"] = in_t
    if isinstance(cached_t, int) and not isinstance(cached_t, bool):
        result["cached"] = cached_t
    if isinstance(out_t, int) and not isinstance(out_t, bool):
        result["output"] = out_t
    return result or None


def launch_watch_terminal(run_dir: Path, cwd: Path) -> Path | None:
    """Create watch.command and launch macOS Terminal.app to tail live progress."""
    if sys.platform != "darwin":
        return None
    watch_script = run_dir / "watch.command"
    short_id = run_dir.name.rsplit("-", 1)[-1]
    title = f"Codex Watch - {cwd.name or str(cwd)} [{short_id}]"
    lines = [
        "#!/bin/sh",
        f"printf '\\033]0;%s\\007' {shlex.quote(title)}",
        (
            f"exec {shlex.quote(sys.executable)} {shlex.quote(str(SCRIPT_ENTRYPOINT.resolve()))} "
            f"watch --run-dir {shlex.quote(str(run_dir))}"
        ),
    ]
    watch_script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(watch_script, 0o755)
    try:
        subprocess.Popen(
            ["open", "-a", "Terminal", str(watch_script)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    return watch_script


def _format_exec_item(item: dict[str, Any], ts_label: str, *, completed: bool) -> tuple[str | None, str | None]:
    itype = str(item.get("type") or "step")
    if not completed:
        if itype in ("command_execution", "commandExecution"):
            cmd = str(item.get("command") or "")
            return f"[{ts_label}] ⚙️  执行命令: {_one_line(cmd, 140)}", f"执行命令: {_one_line(cmd, 60)}"
        return f"[{ts_label}] 🔧 开始 {itype}", itype

    if itype in ("command_execution", "commandExecution"):
        cmd = str(item.get("command") or "")
        exit_code = item.get("exit_code") if "exit_code" in item else item.get("exitCode")
        icon = "✅" if exit_code == 0 else "❌"
        line = f"[{ts_label}] {icon} 命令完成 (exit={exit_code}): {_one_line(cmd, 120)}"
        out = str(item.get("aggregated_output") or item.get("aggregatedOutput") or "").strip()
        if out:
            line += f"\n  ↳ {_one_line(out, 160)}"
        return line, "思考/规划下一步"
    if itype in ("agent_message", "agentMessage"):
        text = str(item.get("text") or "")
        return f"[{ts_label}] 💬 Codex: {_one_line(text, 220)}", None
    if itype in ("file_change", "fileChange", "patch"):
        changes = item.get("changes")
        paths = (
            [str(c.get("path")) for c in changes if isinstance(c, dict) and c.get("path")]
            if isinstance(changes, list)
            else []
        )
        if paths:
            detail = ", ".join(paths[:5]) + (f" 等 {len(paths)} 个文件" if len(paths) > 5 else "")
        else:
            detail = _one_line(str(item), 140)
        return f"[{ts_label}] 📝 文件变更: {detail}", "思考/规划下一步"
    if itype == "reasoning":
        raw_text = item.get("text")
        if not raw_text:
            summary = item.get("summary")
            if isinstance(summary, list):
                raw_text = " ".join(str(x) for x in summary)
            elif summary:
                raw_text = str(summary)
        text = str(raw_text or "")
        return f"[{ts_label}] 🧠 思考: {_one_line(text, 140)}", "思考中"
    if itype == "error":
        msg = str(item.get("message") or item.get("text") or "")
        return f"[{ts_label}] ⚠️  提示/错误: {_one_line(msg, 200)}", None
    return f"[{ts_label}] ✔️  完成 {itype}", None


def format_event_line(obj: dict[str, Any], ts_label: str) -> tuple[str | None, str | None]:
    """Translate an exec JSONL event or app-server JSON-RPC notification into a terminal line."""
    etype = obj.get("type")
    if etype == "worker.steered":
        msg = str(obj.get("message") or "")
        return f"[{ts_label}] 🧭 已注入纠偏 (steer): {_one_line(msg, 180)}", "已注入纠偏"
    if etype == "worker.interrupt_requested":
        return f"[{ts_label}] 🛑 已请求中断 (interrupt)", "正在中断"
    if etype == "worker.idle_timeout":
        secs = obj.get("idle_timeout_seconds", "?")
        return f"[{ts_label}] ⏱️  静默超时 ({secs}s 无新事件)，正在中止", "静默超时"

    # Codex exec JSONL format
    if etype == "thread.started":
        tid = obj.get("thread_id") or extract_thread_id(obj) or "unknown"
        return f"[{ts_label}] 🧵 会话已建立: {tid}", None
    if etype == "turn.started":
        return f"[{ts_label}] ▶️  开始执行", "思考/规划"
    if etype == "item.started":
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        return _format_exec_item(item, ts_label, completed=False)
    if etype == "item.completed":
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        return _format_exec_item(item, ts_label, completed=True)
    if etype in ("error", "turn.failed"):
        msg = str(obj.get("message") or obj.get("error") or obj)
        return f"[{ts_label}] ⚠️  错误: {_one_line(msg, 200)}", None
    if etype == "turn.completed":
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        in_t = usage.get("input_tokens", "?")
        cached_t = usage.get("cached_input_tokens", "?")
        out_t = usage.get("output_tokens", "?")
        return f"[{ts_label}] 🏁 本轮完成 (in={in_t}, cached={cached_t}, out={out_t})", "已完成"

    # Codex app-server JSON-RPC v2 notification format
    method = obj.get("method")
    params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
    if method == "thread/started":
        tid = extract_thread_id(params) or "unknown"
        return f"[{ts_label}] 🧵 会话已建立 (app-server): {tid}", None
    if method == "turn/started":
        return f"[{ts_label}] ▶️  开始执行 (app-server)", "思考/规划"
    if method == "item/started":
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        return _format_exec_item(item, ts_label, completed=False)
    if method == "item/completed":
        item = params.get("item") if isinstance(params.get("item"), dict) else {}
        return _format_exec_item(item, ts_label, completed=True)
    if method == "error":
        err = params.get("error") if isinstance(params.get("error"), dict) else {}
        msg = str(err.get("message") or params)
        will_retry = params.get("willRetry")
        suffix = " (will retry)" if will_retry else ""
        return f"[{ts_label}] ⚠️  错误{suffix}: {_one_line(msg, 200)}", None
    if method == "turn/completed":
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        tstatus = str(turn.get("status") or "completed")
        icon = "🏁" if tstatus == "completed" else ("🛑" if tstatus == "interrupted" else "❌")
        return f"[{ts_label}] {icon} 本轮结束 (status={tstatus})", tstatus
    if method == "thread/tokenUsage/updated":
        tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
        total = tu.get("total") if isinstance(tu.get("total"), dict) else {}
        in_t = total.get("inputTokens", "?")
        cached_t = total.get("cachedInputTokens", "?")
        out_t = total.get("outputTokens", "?")
        return f"[{ts_label}] 📊 Token 用量 (in={in_t}, cached={cached_t}, out={out_t})", None
    return None, None


def run_watch(args: argparse.Namespace) -> int:
    """Monitor a Codex worker run directory in real time with zero LLM token cost."""
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root)
    )
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    events_path = run_dir / "events.jsonl"
    live_path = run_dir / "live.json"
    meta_path = run_dir / "meta.json"

    live = _read_json_safe(live_path) or {}
    meta = _read_json_safe(meta_path)

    action = (meta or {}).get("action") or live.get("action") or "unknown"
    backend = (meta or {}).get("backend") or live.get("backend") or "exec"
    mode = (meta or {}).get("mode") or live.get("mode") or "unknown"
    cwd = (meta or {}).get("cwd") or live.get("cwd") or "unknown"
    initial_state = "DONE" if meta is not None else "RUNNING"

    print("=== CODEX WATCH ===", flush=True)
    print(f"run_dir: {run_dir}", flush=True)
    print(f"action: {action} | backend: {backend} | mode: {mode} | status: {initial_state}", flush=True)
    print(f"cwd: {cwd}", flush=True)
    if (meta or {}).get("worktree_path") or live.get("worktree_path"):
        print(f"worktree_path: {(meta or {}).get('worktree_path') or live.get('worktree_path')}", flush=True)
    print("", flush=True)

    offset = 0
    wall_start = float(live.get("started_at") or time.time())
    last_event_ts = time.monotonic()
    last_hb_ts = time.monotonic()
    current_step = "等待响应"
    dead_grace_ticks = 0

    def drain_events(*, allow_partial: bool) -> bool:
        nonlocal offset, last_event_ts, last_hb_ts, current_step
        if not events_path.exists():
            return False
        emitted = False
        with events_path.open("rb") as f:
            f.seek(offset)
            while True:
                raw_line = f.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n") and not allow_partial:
                    break
                offset = f.tell()
                text = raw_line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                ts_label = dt.datetime.now().strftime("%H:%M:%S")
                formatted, step_hint = format_event_line(obj, ts_label)
                if step_hint:
                    current_step = step_hint
                if formatted:
                    print(formatted, flush=True)
                    emitted = True
                    last_event_ts = time.monotonic()
                    last_hb_ts = last_event_ts
        return emitted

    def print_summary(meta_obj: dict[str, Any]) -> None:
        print("", flush=True)
        print("=== WATCH SUMMARY ===", flush=True)
        print(f"status: {meta_obj.get('status')} (exit_code={meta_obj.get('exit_code')})", flush=True)
        print(f"elapsed_seconds: {meta_obj.get('elapsed_seconds')}", flush=True)
        if meta_obj.get("worktree_path"):
            print(f"worktree_path: {meta_obj.get('worktree_path')}", flush=True)
        if meta_obj.get("receipt_path"):
            print(f"receipt_path: {meta_obj.get('receipt_path')}", flush=True)
        if meta_obj.get("report_path"):
            print(f"report_path: {meta_obj.get('report_path')}", flush=True)

    try:
        if args.no_follow:
            drain_events(allow_partial=True)
            meta = _read_json_safe(meta_path)
            if meta is not None:
                print_summary(meta)
            return 0

        while True:
            meta = _read_json_safe(meta_path)
            if meta is not None:
                drain_events(allow_partial=True)
                print_summary(meta)
                return 0

            emitted = drain_events(allow_partial=False)
            live = _read_json_safe(live_path) or live
            wrapper_pid = live.get("wrapper_pid")
            if wrapper_pid is not None and not _pid_alive(wrapper_pid) and not emitted:
                dead_grace_ticks += 1
                if dead_grace_ticks >= 2:
                    meta = _read_json_safe(meta_path)
                    drain_events(allow_partial=True)
                    if meta is not None:
                        print_summary(meta)
                    else:
                        print("", flush=True)
                        print("后台进程已结束（未检测到 meta.json）。", flush=True)
                    return 0
            else:
                dead_grace_ticks = 0

            now = time.monotonic()
            if (
                args.heartbeat > 0
                and (now - last_event_ts) >= args.heartbeat
                and (now - last_hb_ts) >= args.heartbeat
            ):
                ts_label = dt.datetime.now().strftime("%H:%M:%S")
                waited = int(max(0, time.time() - wall_start))
                idle = int(max(0, now - last_event_ts))
                print(
                    f"[{ts_label}] 💓 运行中... 已等待 {waited}s（距上次事件 {idle}s，当前: {current_step}）",
                    flush=True,
                )
                last_hb_ts = now

            time.sleep(0.4)
    except KeyboardInterrupt:
        print("\n已停止观察（后台 Codex 任务不受影响）。", flush=True)
        return 0
