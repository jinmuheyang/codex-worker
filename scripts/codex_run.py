#!/usr/bin/env python3
"""Zero-polling wrapper around local OpenAI Codex CLI for Antigravity.

Auto-discovers the Codex CLI (including the CLI bundled inside ChatGPT.app),
defaults to `workspace-write` sandbox mode, inherits the user's desktop
`~/.codex/config.toml` model and reasoning effort unless explicitly overridden,
silently logs JSONL events to disk, and prints concise metadata plus the final
report on exit.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

DEFAULT_MODE = "workspace-write"
DEFAULT_TIMEOUT_SECONDS = 21600  # 6 hours
DEFAULT_MAX_INLINE_BYTES = 45000
DEFAULT_RUNS_ROOT = Path.home() / ".gemini" / "codex-worker-runs"

CANDIDATE_CODEX_BINS = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
)


def _is_executable_file(path: str | Path) -> bool:
    p = Path(path).expanduser()
    return p.is_file() and os.access(p, os.X_OK)


def preflight_network_check(timeout: float = 4.0) -> tuple[bool, str]:
    """Verify real HTTPS reachability to Codex endpoints before spawning Codex."""
    targets = (
        "https://chatgpt.com/backend-api/ps/mcp",
        "https://api.openai.com/v1/models",
    )
    errors: list[str] = []
    for url in targets:
        host = urllib.parse.urlparse(url).hostname or url
        req = urllib.request.Request(url, headers={"User-Agent": "codex-worker-preflight/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return True, f"{host} reachable (HTTP {resp.status})"
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(256).decode("utf-8", errors="replace").strip()
            except OSError:
                body = ""
            has_upstream_headers = bool(exc.headers and (exc.headers.get("cf-ray") or exc.headers.get("server")))
            is_blocked = (
                "not allowed by policy" in body.lower()
                or exc.code == 407
                or (exc.code in (502, 503, 504) and not has_upstream_headers)
            )
            if is_blocked:
                errors.append(f"{host}: HTTP {exc.code} ({body or 'blocked'})")
                continue
            return True, f"{host} reachable (HTTP {exc.code})"
        except (urllib.error.URLError, OSError) as exc:
            errors.append(f"{host}: {exc}")
    return False, "; ".join(errors)


def open_thread_in_desktop(thread_id: str) -> None:
    """Open a Codex thread deep link in ChatGPT/Codex desktop app on macOS."""
    if sys.platform != "darwin" or not thread_id:
        return
    url = f"codex://threads/{thread_id}"
    try:
        subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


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
            f"exec {shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} "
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


def _one_line(text: str, limit: int = 160) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)] + "…"


def _pid_alive(pid: Any) -> bool:
    try:
        pid_int = int(pid)
        if pid_int <= 0:
            return False
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (ValueError, TypeError, OSError):
        return False


def find_latest_run_dir(runs_root: Path) -> Path:
    if not runs_root.is_dir():
        raise FileNotFoundError(f"Runs directory does not exist: {runs_root}")
    dirs = [p for p in runs_root.iterdir() if p.is_dir()]
    if not dirs:
        raise FileNotFoundError(f"No run directories found under: {runs_root}")
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return dirs[0]


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def format_event_line(obj: dict[str, Any], ts_label: str) -> tuple[str | None, str | None]:
    """Translate a Codex JSONL event into a readable terminal line and active step hint."""
    etype = obj.get("type")
    if etype == "thread.started":
        tid = obj.get("thread_id") or extract_thread_id(obj) or "unknown"
        return f"[{ts_label}] 🧵 会话已建立: {tid}", None
    if etype == "turn.started":
        return f"[{ts_label}] ▶️  开始执行", "思考/规划"
    if etype == "item.started":
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        itype = str(item.get("type") or "step")
        if itype == "command_execution":
            cmd = str(item.get("command") or "")
            return f"[{ts_label}] ⚙️  执行命令: {_one_line(cmd, 140)}", f"执行命令: {_one_line(cmd, 60)}"
        return f"[{ts_label}] 🔧 开始 {itype}", itype
    if etype == "item.completed":
        item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
        itype = str(item.get("type") or "step")
        if itype == "command_execution":
            cmd = str(item.get("command") or "")
            exit_code = item.get("exit_code")
            icon = "✅" if exit_code == 0 else "❌"
            line = f"[{ts_label}] {icon} 命令完成 (exit={exit_code}): {_one_line(cmd, 120)}"
            out = str(item.get("aggregated_output") or "").strip()
            if out:
                line += f"\n  ↳ {_one_line(out, 160)}"
            return line, "思考/规划下一步"
        if itype == "agent_message":
            text = str(item.get("text") or "")
            return f"[{ts_label}] 💬 Codex: {_one_line(text, 220)}", None
        if itype in ("file_change", "patch"):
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
            text = str(item.get("text") or "")
            return f"[{ts_label}] 🧠 思考: {_one_line(text, 140)}", "思考中"
        if itype == "error":
            msg = str(item.get("message") or item.get("text") or "")
            return f"[{ts_label}] ⚠️  提示/错误: {_one_line(msg, 200)}", None
        return f"[{ts_label}] ✔️  完成 {itype}", None
    if etype in ("error", "turn.failed"):
        msg = str(obj.get("message") or obj.get("error") or obj)
        return f"[{ts_label}] ⚠️  错误: {_one_line(msg, 200)}", None
    if etype == "turn.completed":
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        in_t = usage.get("input_tokens", "?")
        cached_t = usage.get("cached_input_tokens", "?")
        out_t = usage.get("output_tokens", "?")
        return f"[{ts_label}] 🏁 本轮完成 (in={in_t}, cached={cached_t}, out={out_t})", "已完成"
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
    mode = (meta or {}).get("mode") or live.get("mode") or "unknown"
    cwd = (meta or {}).get("cwd") or live.get("cwd") or "unknown"
    initial_state = "DONE" if meta is not None else "RUNNING"

    print("=== CODEX WATCH ===", flush=True)
    print(f"run_dir: {run_dir}", flush=True)
    print(f"action: {action} | mode: {mode} | status: {initial_state}", flush=True)
    print(f"cwd: {cwd}", flush=True)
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
        if meta_obj.get("report_path"):
            print(f"report_path: {meta_obj.get('report_path')}", flush=True)
        if meta_obj.get("open_cmd"):
            print(f"open_cmd: {meta_obj.get('open_cmd')}", flush=True)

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


def find_codex_bin(explicit_bin: str | None = None) -> str:
    """Resolve the local Codex CLI executable path."""
    if explicit_bin:
        expanded = str(Path(explicit_bin).expanduser())
        if _is_executable_file(expanded):
            return expanded
        raise FileNotFoundError(f"Specified --codex-bin is not an executable file: {expanded}")

    env_bin = os.environ.get("CODEX_BIN")
    if env_bin:
        expanded = str(Path(env_bin).expanduser())
        if _is_executable_file(expanded):
            return expanded
        raise FileNotFoundError(f"CODEX_BIN is not an executable file: {expanded}")

    found = shutil.which("codex")
    if found:
        return found

    for candidate in CANDIDATE_CODEX_BINS:
        if _is_executable_file(candidate):
            return candidate

    raise FileNotFoundError(
        "Could not find `codex` CLI in PATH, ChatGPT.app/Codex.app bundles, or Homebrew paths."
    )


def load_prompt(prompt: str | None, prompt_file: str | None, *, allow_empty_dry_run: bool = False) -> str:
    """Load prompt text from --prompt-file, --prompt, or stdin."""
    if prompt_file:
        return Path(prompt_file).expanduser().read_text(encoding="utf-8")
    if prompt is not None:
        if prompt == "-":
            return sys.stdin.read()
        return prompt
    if not sys.stdin.isatty():
        data = sys.stdin.read()
        if data or not allow_empty_dry_run:
            return data
    if allow_empty_dry_run:
        return "<dry-run>"
    raise ValueError("Provide --prompt-file, --prompt, or pipe prompt via stdin.")


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate text safely to at most max_bytes UTF-8 bytes without splitting code points."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def extract_thread_id(obj: Any) -> str | None:
    if not isinstance(obj, dict):
        return None
    for key in ("thread_id", "session_id", "conversation_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("thread", "session", "payload", "data"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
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
            item = obj.get("item")
            if isinstance(item, dict) and item.get("type") in ("agent_message", "message"):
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
    return last_msg


def tail_text(path: Path, max_chars: int = 3000) -> str:
    if not path.exists():
        return ""
    data = path.read_text(encoding="utf-8", errors="replace")
    if len(data) <= max_chars:
        return data.strip()
    return "...(truncated)...\n" + data[-max_chars:].strip()


def _append_common_model_args(cmd: list[str], args: argparse.Namespace) -> None:
    if args.model:
        cmd += ["-m", args.model]
    if args.effort:
        cmd += ["-c", f'model_reasoning_effort="{args.effort}"']


def build_command(args: argparse.Namespace, codex_bin: str, cwd: Path, report_path: Path) -> list[str]:
    """Construct the `codex exec` or `codex exec resume` command line."""
    if args.action == "start":
        cmd = [
            codex_bin,
            "exec",
            "-C",
            str(cwd),
            "--json",
            "-o",
            str(report_path),
        ]
        _append_common_model_args(cmd, args)
        if args.mode == "read-only":
            cmd += ["-s", "read-only", "-c", 'approval_policy="never"']
        elif args.mode == "workspace-write":
            cmd += ["-s", "workspace-write", "-c", 'approval_policy="never"']
        elif args.mode == "full-access":
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            raise ValueError(f"Unsupported mode: {args.mode}")
        if args.worktree:
            cmd += ["--worktree"]
        for extra_dir in args.add_dir:
            cmd += ["--add-dir", str(Path(extra_dir).expanduser().resolve())]
        if args.skip_git_repo_check:
            cmd += ["--skip-git-repo-check"]
        if args.ephemeral:
            cmd += ["--ephemeral"]
        cmd += ["-"]
        return cmd

    if args.action == "resume":
        cmd = [
            codex_bin,
            "exec",
            "resume",
            "--json",
            "-o",
            str(report_path),
        ]
        _append_common_model_args(cmd, args)
        if args.mode == "read-only":
            cmd += ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
        elif args.mode == "workspace-write":
            cmd += ["-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="never"']
        elif args.mode == "full-access":
            cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        else:
            raise ValueError(f"Unsupported mode: {args.mode}")
        if args.worktree:
            cmd += ["--worktree"]
        if args.skip_git_repo_check:
            cmd += ["--skip-git-repo-check"]
        if args.ephemeral:
            cmd += ["--ephemeral"]
        cmd += [args.thread_id, "-"]
        return cmd

    raise ValueError(f"Unsupported action: {args.action}")


def run_codex(args: argparse.Namespace) -> int:
    codex_bin = find_codex_bin(args.codex_bin)
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise FileNotFoundError(f"Target working directory does not exist: {cwd}")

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
        cmd = build_command(args, codex_bin, cwd, placeholder_report)
        print("=== CODEX DRY RUN ===")
        print(f"codex_bin: {codex_bin}")
        print(f"action: {args.action}")
        print(f"cwd: {cwd}")
        print(f"mode: {args.mode}")
        print(f"model: {model_label}")
        print(f"effort: {effort_label}")
        print(f"preflight: {'disabled' if args.no_preflight else 'enabled'}")
        print(f"watch_terminal: {'enabled (Terminal.app)' if args.watch_terminal else 'disabled'}")
        print(f"open_after_exit: {'enabled' if args.open else 'disabled'}")
        print(f"command: {shlex.join(cmd)}")
        return 0

    if not args.no_preflight:
        ok, detail = preflight_network_check()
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
    meta_path = run_dir / "meta.json"

    prompt_path.write_text(prompt_text + "\n", encoding="utf-8")

    cmd = build_command(args, codex_bin, cwd, report_path)
    display_cmd = shlex.join(cmd)

    state: dict[str, Any] = {
        "thread_id": args.thread_id if args.action == "resume" else None,
        "events_count": 0,
        "usage": None,
        "error_events": [],
        "network_aborted": False,
    }

    start_time = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    live_path = run_dir / "live.json"
    watch_script: Path | None = None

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

        live_payload = {
            "pid": proc.pid,
            "wrapper_pid": os.getpid(),
            "action": args.action,
            "mode": args.mode,
            "cwd": str(cwd),
            "started_at": time.time(),
            "started_at_iso": dt.datetime.now().isoformat(timespec="seconds"),
        }
        live_path.write_text(json.dumps(live_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if args.watch_terminal:
            watch_script = launch_watch_terminal(run_dir, cwd)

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

        timeout = args.timeout if args.timeout and args.timeout > 0 else None
        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                exit_code = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                exit_code = proc.wait()

        reader.join(timeout=5)

    elapsed = round(time.monotonic() - start_time, 2)
    err_tail = tail_text(stderr_path)
    combined_err = (err_tail + "\n" + json.dumps(state["error_events"], ensure_ascii=False)).lower()
    active_writer_locked = "already has an active writer" in combined_err

    if state["network_aborted"]:
        status = "network_error"
    elif timed_out:
        status = "timeout"
    elif exit_code == 0:
        status = "ok"
    elif active_writer_locked:
        status = "locked_by_desktop"
    else:
        status = "error"

    report_text = ""
    if report_path.exists():
        report_text = report_path.read_text(encoding="utf-8", errors="replace").strip()
    if not report_text:
        fallback = extract_last_message_from_events(events_path)
        if fallback:
            report_text = fallback
            report_path.write_text(report_text + "\n", encoding="utf-8")

    open_cmd = f'open "codex://threads/{state["thread_id"]}"' if state["thread_id"] else None

    meta = {
        "action": args.action,
        "status": status,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "network_aborted": state["network_aborted"],
        "active_writer_locked": active_writer_locked,
        "codex_bin": codex_bin,
        "mode": args.mode,
        "model": args.model,
        "effort": args.effort,
        "cwd": str(cwd),
        "thread_id": state["thread_id"],
        "open_cmd": open_cmd,
        "watch_script": str(watch_script) if watch_script else None,
        "elapsed_seconds": elapsed,
        "events_count": state["events_count"],
        "usage": state["usage"],
        "command": display_cmd,
        "run_dir": str(run_dir),
        "prompt_path": str(prompt_path),
        "report_path": str(report_path),
        "events_path": str(events_path),
        "stderr_path": str(stderr_path),
        "report_bytes": len(report_text.encode("utf-8")),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if state["thread_id"] and args.open:
        open_thread_in_desktop(state["thread_id"])

    print("=== CODEX RUN COMPLETE ===")
    print(f"status: {status} (exit_code={exit_code})")
    if active_writer_locked:
        print(
            "hint: Thread is currently open/locked by ChatGPT/Codex desktop app (active writer). "
            "Switch away from or close this thread in the desktop app, then retry resume."
        )
    print(f"action: {args.action}")
    print(f"codex_bin: {codex_bin}")
    print(f"mode: {args.mode}")
    print(f"model: {model_label} (effort={effort_label})")
    print(f"cwd: {cwd}")
    print(f"thread_id: {state['thread_id'] or 'unknown'}")
    if open_cmd:
        print(f"open_cmd: {open_cmd}")
    print(f"elapsed_seconds: {elapsed}")
    print(f"events_count: {state['events_count']}")
    if state["usage"]:
        print(f"usage: {json.dumps(state['usage'], ensure_ascii=False)}")
    print(f"command: {display_cmd}")
    print(f"run_dir: {run_dir}")
    print(f"prompt_path: {prompt_path}")
    print(f"report_path: {report_path}")
    print(f"events_path: {events_path}")
    print(f"stderr_path: {stderr_path}")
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
    return exit_code if exit_code and exit_code != 0 else 1


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run local Codex CLI non-interactively with zero polling.")
    subparsers = parser.add_subparsers(dest="action", required=True)

    def add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--cwd", default=os.getcwd(), help="Project root working directory for Codex.")
        sub.add_argument("--prompt", default=None, help="Prompt string (or '-' for stdin).")
        sub.add_argument("--prompt-file", default=None, help="Path to UTF-8 markdown/text file containing prompt.")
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
            help="Codex model slug (defaults to ~/.codex/config.toml desktop config).",
        )
        sub.add_argument(
            "--effort",
            default=None,
            help="Reasoning effort (defaults to ~/.codex/config.toml desktop config).",
        )
        sub.add_argument(
            "--codex-bin",
            default=None,
            help="Explicit path to codex CLI binary (defaults to PATH / ChatGPT.app bundle discovery).",
        )
        sub.add_argument(
            "--worktree",
            action="store_true",
            help="Run Codex in a new managed Git worktree.",
        )
        sub.add_argument(
            "--skip-git-repo-check",
            action="store_true",
            help="Allow running Codex outside a Git repository.",
        )
        sub.add_argument(
            "--ephemeral",
            action="store_true",
            help="Run without persisting Codex session files to disk.",
        )
        sub.add_argument(
            "--dry-run",
            action="store_true",
            help="Print resolved binary and command without executing or creating run directories.",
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
            "--open",
            action="store_true",
            help="Auto-open the thread in ChatGPT/Codex desktop app immediately after Codex exits (disabled by default to avoid locking subsequent resumes).",
        )
        sub.add_argument(
            "--timeout",
            type=int,
            default=DEFAULT_TIMEOUT_SECONDS,
            help=f"Wall-clock timeout in seconds (0 = unlimited; default: {DEFAULT_TIMEOUT_SECONDS}).",
        )
        sub.add_argument("--run-dir", default=None, help="Directory to store run logs and report.")
        sub.add_argument(
            "--max-inline-bytes",
            type=int,
            default=DEFAULT_MAX_INLINE_BYTES,
            help=f"Safety cap for stdout report bytes (0 = no cap; default: {DEFAULT_MAX_INLINE_BYTES}).",
        )

    p_start = subparsers.add_parser("start", help="Start a new Codex session.")
    add_common(p_start)
    p_start.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional writable directory alongside primary workspace (repeatable; start only).",
    )

    p_resume = subparsers.add_parser("resume", help="Resume an existing Codex session by thread_id.")
    add_common(p_resume)
    p_resume.add_argument("--thread-id", required=True, help="Codex thread/session UUID to resume.")

    p_watch = subparsers.add_parser("watch", help="Watch real-time Codex run progress in terminal (0 token cost).")
    p_watch.add_argument(
        "--run-dir",
        default=None,
        help="Specific run directory to watch (defaults to latest under --runs-root).",
    )
    p_watch.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-worker runs (default: {DEFAULT_RUNS_ROOT}).",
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

    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    try:
        args = parse_args(argv)
        if args.action == "watch":
            return run_watch(args)
        return run_codex(args)
    except Exception as exc:
        print(f"codex_run.py error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
