#!/usr/bin/env python3
"""Zero-polling wrapper around local OpenAI Codex CLI for Antigravity.

Supports two backends:
- `exec` (default): `codex exec` / `codex exec resume` (supports `--worktree`).
- `app-server`: `codex app-server --stdio` JSON-RPC v2 with a local atomic
  control channel (`run_dir/control/`) enabling live `status`, `steer`, and
  `interrupt` mid-turn.

Both backends auto-discover the Codex CLI (including ChatGPT.app/Codex.app
bundles), default to `workspace-write`, inherit `~/.codex/config.toml` model
and reasoning defaults unless overridden, support structured JSON receipts
(`--receipt {review,task}` or `--output-schema <file>`), silently log events to
disk, and print concise metadata plus the final report on exit.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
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

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None

DEFAULT_MODE = "workspace-write"
DEFAULT_BACKEND = "exec"
DEFAULT_TIMEOUT_SECONDS = 21600  # 6 hours
DEFAULT_MAX_INLINE_BYTES = 45000
DEFAULT_RUNS_ROOT = Path.home() / ".gemini" / "codex-worker-runs"

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = SKILL_ROOT / "schemas"
RECEIPT_PRESETS: dict[str, Path] = {
    "review": SCHEMAS_DIR / "review-receipt.json",
    "task": SCHEMAS_DIR / "task-receipt.json",
}

CANDIDATE_CODEX_BINS = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
    "/opt/homebrew/bin/codex",
    "/usr/local/bin/codex",
)


class _RpcError(RuntimeError):
    """Raised when a JSON-RPC call to `codex app-server` returns an error."""

    def __init__(self, message: str, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


def _is_executable_file(path: str | Path) -> bool:
    p = Path(path).expanduser()
    return p.is_file() and os.access(p, os.X_OK)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def resolve_output_schema(
    output_schema: str | None,
    receipt: str | None,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Resolve and validate an optional JSON Schema from --output-schema or --receipt."""
    if output_schema and receipt:
        raise ValueError("Specify either --output-schema or --receipt, not both.")
    if receipt:
        preset_path = RECEIPT_PRESETS.get(receipt)
        if preset_path is None:
            raise ValueError(f"Unknown receipt preset: {receipt}")
        schema_path = preset_path.resolve()
    elif output_schema:
        schema_path = Path(output_schema).expanduser().resolve()
    else:
        return None, None

    if not schema_path.is_file():
        raise FileNotFoundError(f"Output schema file does not exist: {schema_path}")
    try:
        schema_obj = json.loads(schema_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Output schema is not valid JSON ({schema_path}): {exc}") from exc
    if not isinstance(schema_obj, dict):
        raise ValueError(f"Output schema must be a JSON object ({schema_path}).")
    return schema_path, schema_obj


def extract_receipt_json(report_text: str) -> Any | None:
    """Parse structured JSON receipt from final report text (raw or fenced)."""
    text = report_text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.match(r"^```(?:json)?\s*\n(.*?)\n```\s*$", text, re.S)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            return None
    return None


def resolve_preflight_targets() -> tuple[str, ...]:
    """Resolve HTTPS preflight URLs from active ~/.codex/config.toml provider or defaults."""
    default_targets = (
        "https://chatgpt.com/backend-api/ps/mcp",
        "https://api.openai.com/v1/models",
    )

    base_url: str | None = None
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
    config_path = codex_home / "config.toml"

    if tomllib is not None and config_path.is_file():
        try:
            cfg = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except Exception:
            cfg = None
        if isinstance(cfg, dict):
            provider_name = cfg.get("model_provider")
            providers = cfg.get("model_providers")
            if isinstance(provider_name, str) and isinstance(providers, dict):
                pcfg = providers.get(provider_name)
                if isinstance(pcfg, dict) and isinstance(pcfg.get("base_url"), str):
                    candidate = pcfg["base_url"].strip()
                    if candidate.startswith(("http://", "https://")):
                        base_url = candidate

    if not base_url:
        env_base = (os.environ.get("OPENAI_BASE_URL") or "").strip()
        if env_base.startswith(("http://", "https://")):
            base_url = env_base

    if not base_url:
        return default_targets

    trimmed = base_url.rstrip("/")
    parsed = urllib.parse.urlparse(trimmed)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else trimmed
    candidates: list[str] = []
    for url in (f"{trimmed}/models", trimmed, origin):
        if url and url not in candidates:
            candidates.append(url)
    return tuple(candidates)


def preflight_network_check(timeout: float = 5.0) -> tuple[bool, str]:
    """Verify real HTTP(S) reachability to the configured Codex endpoint before spawning Codex."""
    targets = resolve_preflight_targets()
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


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def find_latest_run_dir(runs_root: Path, *, active_steerable_only: bool = False) -> Path:
    if not runs_root.is_dir():
        raise FileNotFoundError(f"Runs directory does not exist: {runs_root}")
    dirs = [p for p in runs_root.iterdir() if p.is_dir()]
    if not dirs:
        raise FileNotFoundError(f"No run directories found under: {runs_root}")
    dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if active_steerable_only:
        for d in dirs:
            if (d / "meta.json").exists():
                continue
            live = _read_json_safe(d / "live.json")
            if (
                live
                and live.get("steerable")
                and live.get("control_dir")
                and _pid_alive(live.get("wrapper_pid"))
            ):
                return d
    return dirs[0]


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
    # Synthetic worker control events
    etype = obj.get("type")
    if etype == "worker.steered":
        msg = str(obj.get("message") or "")
        return f"[{ts_label}] 🧭 已注入纠偏 (steer): {_one_line(msg, 180)}", "已注入纠偏"
    if etype == "worker.interrupt_requested":
        return f"[{ts_label}] 🛑 已请求中断 (interrupt)", "正在中断"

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
        if meta_obj.get("receipt_path"):
            print(f"receipt_path: {meta_obj.get('receipt_path')}", flush=True)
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


def build_command(
    args: argparse.Namespace,
    codex_bin: str,
    cwd: Path,
    report_path: Path,
    schema_path: Path | None = None,
) -> list[str]:
    """Construct the `codex exec` / `codex exec resume` / `codex app-server` command line."""
    if args.backend == "app-server":
        return [codex_bin, "app-server", "--stdio"]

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
        for extra_dir in getattr(args, "add_dir", []) or []:
            cmd += ["--add-dir", str(Path(extra_dir).expanduser().resolve())]
        if args.skip_git_repo_check:
            cmd += ["--skip-git-repo-check"]
        if args.ephemeral:
            cmd += ["--ephemeral"]
        if schema_path is not None:
            cmd += ["--output-schema", str(schema_path)]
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
        if schema_path is not None:
            cmd += ["--output-schema", str(schema_path)]
        cmd += [args.thread_id, "-"]
        return cmd

    raise ValueError(f"Unsupported action: {args.action}")


def _terminate_process_group(proc: subprocess.Popen[Any], grace_seconds: float = 5.0) -> int:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        return proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return proc.wait()


def _send_control_command(control_dir: Path, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    req_id = uuid.uuid4().hex
    req_path = control_dir / f"req-{req_id}.json"
    resp_path = control_dir / f"resp-{req_id}.json"
    _write_json_atomic(req_path, {"id": req_id, **payload})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if resp_path.exists():
            data = _read_json_safe(resp_path)
            try:
                resp_path.unlink()
            except OSError:
                pass
            if data is None:
                raise RuntimeError(f"Malformed control response in {resp_path}")
            return data
        time.sleep(0.05)
    try:
        if req_path.exists():
            req_path.unlink()
    except OSError:
        pass
    raise TimeoutError(f"Timed out waiting for worker control response in {control_dir}")


def _run_exec_backend(
    args: argparse.Namespace,
    cmd: list[str],
    cwd: Path,
    prompt_text: str,
    run_dir: Path,
    events_path: Path,
    stderr_path: Path,
    report_path: Path,
    live_path: Path,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "thread_id": args.thread_id if args.action == "resume" else None,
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
        "active_writer_locked": False,
        "status": "error",
        "report_text": "",
    }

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
            "backend": "exec",
            "steerable": False,
            "control_dir": None,
            "mode": args.mode,
            "cwd": str(cwd),
            "thread_id": state["thread_id"],
            "started_at": time.time(),
            "started_at_iso": dt.datetime.now().isoformat(timespec="seconds"),
        }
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

        timeout = args.timeout if args.timeout and args.timeout > 0 else None
        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            state["timed_out"] = True
            exit_code = _terminate_process_group(proc, grace_seconds=10.0)

        reader.join(timeout=5)
        state["exit_code"] = exit_code

    err_tail = tail_text(stderr_path)
    combined_err = (err_tail + "\n" + json.dumps(state["error_events"], ensure_ascii=False)).lower()
    active_writer_locked = "already has an active writer" in combined_err
    state["active_writer_locked"] = active_writer_locked

    if state["network_aborted"]:
        state["status"] = "network_error"
    elif state["timed_out"]:
        state["status"] = "timeout"
    elif state["exit_code"] == 0:
        state["status"] = "ok"
    elif active_writer_locked:
        state["status"] = "locked_by_desktop"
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


def _run_app_server_backend(
    args: argparse.Namespace,
    cmd: list[str],
    cwd: Path,
    prompt_text: str,
    run_dir: Path,
    job_id: str,
    events_path: Path,
    stderr_path: Path,
    report_path: Path,
    live_path: Path,
    schema_obj: dict[str, Any] | None,
) -> dict[str, Any]:
    start_wall = time.time()
    start_mono = time.monotonic()
    control_dir = run_dir / "control"
    control_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(control_dir, 0o700)
    except OSError:
        pass

    state_lock = threading.Lock()
    stdin_lock = threading.Lock()
    events_lock = threading.Lock()
    rpc_lock = threading.Lock()
    next_rpc_id = [1]
    pending_rpcs: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
    turn_done_event = threading.Event()
    stop_control_event = threading.Event()

    state: dict[str, Any] = {
        "thread_id": args.thread_id if args.action == "resume" else None,
        "turn_id": None,
        "turn_status": None,
        "current_step": "初始化 app-server",
        "events_count": 0,
        "usage": None,
        "error_events": [],
        "network_aborted": False,
        "steers_sent": 0,
        "interrupted": False,
        "interrupt_requested": False,
        "watch_script": None,
        "exit_code": 0,
        "timed_out": False,
        "active_writer_locked": False,
        "status": "error",
        "report_text": "",
        "last_agent_message": "",
        "delta_buffers": {},
        "changed_files": [],
        "recent_items": [],
        "control_dir": str(control_dir),
    }

    events_f = events_path.open("wb")
    control_thread: threading.Thread | None = None
    control_workers_lock = threading.Lock()
    control_workers: set[threading.Thread] = set()

    def append_event_bytes(raw_line: bytes) -> None:
        with events_lock:
            events_f.write(raw_line)
            if not raw_line.endswith(b"\n"):
                events_f.write(b"\n")
            events_f.flush()
        with state_lock:
            state["events_count"] += 1

    def append_synthetic_event(obj: dict[str, Any]) -> None:
        append_event_bytes((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def record_recent(text: str) -> None:
        items: list[str] = state["recent_items"]
        items.append(_one_line(text, 160))
        if len(items) > 12:
            del items[:-12]

    def write_live(pid: int) -> None:
        with state_lock:
            payload = {
                "pid": pid,
                "wrapper_pid": os.getpid(),
                "action": args.action,
                "backend": "app-server",
                "steerable": True,
                "control_dir": str(control_dir),
                "mode": args.mode,
                "cwd": str(cwd),
                "thread_id": state["thread_id"],
                "turn_id": state["turn_id"],
                "steers_sent": state["steers_sent"],
                "started_at": start_wall,
                "started_at_iso": dt.datetime.fromtimestamp(start_wall).isoformat(timespec="seconds"),
            }
        _write_json_atomic(live_path, payload)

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

        def send_json(obj: dict[str, Any]) -> None:
            raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
            with stdin_lock:
                proc.stdin.write(raw)
                proc.stdin.flush()

        def rpc_call(method: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
            ev = threading.Event()
            box: dict[str, Any] = {}
            with rpc_lock:
                req_id = next_rpc_id[0]
                next_rpc_id[0] += 1
                pending_rpcs[req_id] = (ev, box)
            try:
                send_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            except OSError as exc:
                with rpc_lock:
                    pending_rpcs.pop(req_id, None)
                raise _RpcError(f"Failed sending {method}: {exc}") from exc
            if not ev.wait(timeout=timeout):
                with rpc_lock:
                    pending_rpcs.pop(req_id, None)
                raise _RpcError(f"Timed out waiting for app-server RPC response: {method}")
            if "error" in box:
                err = box["error"]
                if isinstance(err, dict):
                    raise _RpcError(str(err.get("message") or err), err.get("code"), err.get("data"))
                raise _RpcError(str(err))
            result = box.get("result")
            return result if isinstance(result, dict) else {"value": result}

        def handle_server_request(req_id: Any, method: str) -> None:
            if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                reply: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "result": {"decision": "decline"}}
            else:
                reply = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32601,
                        "message": f"Non-interactive codex-worker declined server request: {method}",
                    },
                }
            try:
                send_json(reply)
            except OSError:
                pass

        def consume_stdout() -> None:
            got_meaningful_event = False
            startup_reconnect_errors = 0
            try:
                for raw_line in proc.stdout:  # type: ignore[union-attr]
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except json.JSONDecodeError:
                        append_event_bytes(raw_line)
                        continue
                    if not isinstance(obj, dict):
                        append_event_bytes(raw_line)
                        continue

                    # JSON-RPC Response to one of our requests
                    if "id" in obj and ("result" in obj or "error" in obj) and "method" not in obj:
                        req_id = obj["id"]
                        with rpc_lock:
                            entry = pending_rpcs.pop(req_id, None)
                        if entry is not None:
                            ev, box = entry
                            if "error" in obj:
                                box["error"] = obj["error"]
                            else:
                                box["result"] = obj.get("result")
                            ev.set()
                        continue

                    # ServerRequest (requires a reply so app-server never deadlocks)
                    if "id" in obj and "method" in obj:
                        append_event_bytes(raw_line)
                        handle_server_request(obj["id"], str(obj["method"]))
                        continue

                    # Notification
                    append_event_bytes(raw_line)
                    method = obj.get("method")
                    params = obj.get("params") if isinstance(obj.get("params"), dict) else {}

                    if method == "thread/started":
                        tid = extract_thread_id(params)
                        if tid:
                            with state_lock:
                                state["thread_id"] = tid
                                state["current_step"] = "会话已建立"
                    elif method == "turn/started":
                        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                        tid_turn = turn.get("id")
                        with state_lock:
                            if isinstance(tid_turn, str) and tid_turn:
                                state["turn_id"] = tid_turn
                            state["current_step"] = "思考/规划"
                    elif method == "item/agentMessage/delta":
                        item_id = str(params.get("itemId") or "default")
                        delta = str(params.get("delta") or "")
                        if delta:
                            got_meaningful_event = True
                            with state_lock:
                                state["delta_buffers"][item_id] = state["delta_buffers"].get(item_id, "") + delta
                    elif method == "item/started":
                        item = params.get("item") if isinstance(params.get("item"), dict) else {}
                        itype = str(item.get("type") or "step")
                        with state_lock:
                            if itype == "commandExecution":
                                state["current_step"] = f"执行命令: {_one_line(str(item.get('command') or ''), 60)}"
                            else:
                                state["current_step"] = f"执行 {itype}"
                    elif method == "item/completed":
                        item = params.get("item") if isinstance(params.get("item"), dict) else {}
                        itype = str(item.get("type") or "step")
                        if itype != "error":
                            got_meaningful_event = True
                        with state_lock:
                            if itype == "agentMessage":
                                msg = str(item.get("text") or "").strip()
                                if msg:
                                    state["last_agent_message"] = msg
                                    record_recent(f"agentMessage: {msg}")
                            elif itype == "commandExecution":
                                cmd_str = str(item.get("command") or "")
                                ec = item.get("exitCode")
                                state["current_step"] = "思考/规划下一步"
                                record_recent(f"cmd(exit={ec}): {cmd_str}")
                            elif itype == "fileChange":
                                changes = item.get("changes")
                                if isinstance(changes, list):
                                    for ch in changes:
                                        if isinstance(ch, dict) and ch.get("path"):
                                            p_str = str(ch["path"])
                                            if p_str not in state["changed_files"]:
                                                state["changed_files"].append(p_str)
                                state["current_step"] = "思考/规划下一步"
                                record_recent(f"fileChange: {len(state['changed_files'])} file(s)")
                            elif itype == "reasoning":
                                state["current_step"] = "思考中"
                    elif method == "thread/tokenUsage/updated":
                        tu = params.get("tokenUsage")
                        if isinstance(tu, dict):
                            with state_lock:
                                state["usage"] = tu
                    elif method == "error":
                        err = params.get("error") if isinstance(params.get("error"), dict) else {}
                        err_msg = str(err.get("message") or params)
                        err_info = err.get("codexErrorInfo")
                        with state_lock:
                            state["error_events"].append(params)
                        msg_lower = (err_msg + " " + json.dumps(err_info, ensure_ascii=False)).lower()
                        if "already has an active writer" in msg_lower:
                            with state_lock:
                                state["active_writer_locked"] = True
                        if not got_meaningful_event and any(
                            tok in msg_lower
                            for tok in ("httpconnectionfailed", "reconnecting", "waiting for network", "connection failed")
                        ):
                            startup_reconnect_errors += 1
                            if startup_reconnect_errors >= 3:
                                with state_lock:
                                    state["network_aborted"] = True
                                turn_done_event.set()
                                try:
                                    os.killpg(proc.pid, signal.SIGTERM)
                                except ProcessLookupError:
                                    pass
                    elif method == "turn/completed":
                        got_meaningful_event = True
                        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                        tstatus = str(turn.get("status") or "completed")
                        with state_lock:
                            state["turn_status"] = tstatus
                            state["current_step"] = tstatus
                            if isinstance(turn.get("error"), dict):
                                state["error_events"].append(turn["error"])
                            if isinstance(turn.get("items"), list):
                                for titem in turn["items"]:
                                    if isinstance(titem, dict) and titem.get("type") == "agentMessage":
                                        msg = str(titem.get("text") or "").strip()
                                        if msg:
                                            state["last_agent_message"] = msg
                            if tstatus == "interrupted":
                                state["interrupted"] = True
                        turn_done_event.set()
            finally:
                with rpc_lock:
                    for _, (ev, box) in list(pending_rpcs.items()):
                        box["error"] = {"code": -32000, "message": "app-server stdout closed unexpectedly"}
                        ev.set()
                    pending_rpcs.clear()
                turn_done_event.set()

        def handle_control_request(proc_req_path: Path) -> None:
            req_id = ""
            try:
                req = _read_json_safe(proc_req_path) or {}
                req_id = str(req.get("id") or proc_req_path.stem.replace("proc-", ""))
                cmd_name = req.get("cmd")

                if cmd_name == "status":
                    with state_lock:
                        resp: dict[str, Any] = {
                            "ok": True,
                            "running": not turn_done_event.is_set(),
                            "backend": "app-server",
                            "steerable": not turn_done_event.is_set(),
                            "run_dir": str(run_dir),
                            "cwd": str(cwd),
                            "mode": args.mode,
                            "thread_id": state["thread_id"],
                            "turn_id": state["turn_id"],
                            "turn_status": state["turn_status"],
                            "current_step": state["current_step"],
                            "elapsed_seconds": round(time.monotonic() - start_mono, 2),
                            "events_count": state["events_count"],
                            "steers_sent": state["steers_sent"],
                            "changed_files": list(state["changed_files"]),
                            "recent_items": list(state["recent_items"][-5:]),
                            "usage": state["usage"],
                        }
                elif cmd_name == "steer":
                    message = str(req.get("message") or "").strip()
                    with state_lock:
                        tid = state["thread_id"]
                        turn_id = state["turn_id"]
                        done = turn_done_event.is_set()
                    if not message:
                        resp = {"ok": False, "error": "Steer message cannot be empty."}
                    elif done or not tid or not turn_id:
                        resp = {"ok": False, "error": "No active turn available to steer."}
                    else:
                        try:
                            sres = rpc_call(
                                "turn/steer",
                                {
                                    "threadId": tid,
                                    "expectedTurnId": turn_id,
                                    "input": [{"type": "text", "text": message}],
                                },
                                timeout=15.0,
                            )
                            with state_lock:
                                state["steers_sent"] += 1
                                new_turn_id = sres.get("turnId")
                                if isinstance(new_turn_id, str) and new_turn_id:
                                    state["turn_id"] = new_turn_id
                                steers_sent = state["steers_sent"]
                                active_turn_id = state["turn_id"]
                                record_recent(f"steer: {message}")
                            append_synthetic_event(
                                {
                                    "type": "worker.steered",
                                    "thread_id": tid,
                                    "turn_id": active_turn_id,
                                    "message": message,
                                }
                            )
                            write_live(proc.pid)
                            resp = {
                                "ok": True,
                                "thread_id": tid,
                                "turn_id": active_turn_id,
                                "steers_sent": steers_sent,
                            }
                        except _RpcError as exc:
                            resp = {"ok": False, "error": str(exc)}
                elif cmd_name == "interrupt":
                    with state_lock:
                        tid = state["thread_id"]
                        turn_id = state["turn_id"]
                        done = turn_done_event.is_set()
                    if done or not tid or not turn_id:
                        resp = {"ok": False, "error": "No active turn available to interrupt."}
                    else:
                        try:
                            rpc_call("turn/interrupt", {"threadId": tid, "turnId": turn_id}, timeout=15.0)
                            with state_lock:
                                state["interrupt_requested"] = True
                                state["current_step"] = "正在中断"
                                record_recent("interrupt requested")
                            append_synthetic_event(
                                {
                                    "type": "worker.interrupt_requested",
                                    "thread_id": tid,
                                    "turn_id": turn_id,
                                }
                            )
                            resp = {"ok": True, "thread_id": tid, "turn_id": turn_id}
                        except _RpcError as exc:
                            resp = {"ok": False, "error": str(exc)}
                else:
                    resp = {"ok": False, "error": f"Unknown control command: {cmd_name}"}

                if req_id:
                    _write_json_atomic(control_dir / f"resp-{req_id}.json", resp)
            except Exception as exc:
                if req_id:
                    try:
                        _write_json_atomic(control_dir / f"resp-{req_id}.json", {"ok": False, "error": str(exc)})
                    except OSError:
                        pass
            finally:
                try:
                    if proc_req_path.exists():
                        proc_req_path.unlink()
                except OSError:
                    pass

        def control_server_loop() -> None:
            while not stop_control_event.is_set():
                try:
                    req_files = sorted(control_dir.glob("req-*.json"))
                except OSError:
                    req_files = []
                for req_path in req_files:
                    proc_req_path = req_path.with_name(req_path.name.replace("req-", "proc-", 1))
                    try:
                        os.replace(req_path, proc_req_path)
                    except OSError:
                        continue

                    def _run_worker(p: Path) -> None:
                        try:
                            handle_control_request(p)
                        finally:
                            with control_workers_lock:
                                control_workers.discard(threading.current_thread())

                    t = threading.Thread(target=_run_worker, args=(proc_req_path,), daemon=True)
                    with control_workers_lock:
                        control_workers.add(t)
                    t.start()
                stop_control_event.wait(timeout=0.08)

        reader = threading.Thread(target=consume_stdout, daemon=True)
        reader.start()

        try:
            control_thread = threading.Thread(target=control_server_loop, daemon=True)
            control_thread.start()

            write_live(proc.pid)
            if args.watch_terminal:
                state["watch_script"] = launch_watch_terminal(run_dir, cwd)

            # 1. Initialize handshake
            rpc_call(
                "initialize",
                {
                    "clientInfo": {
                        "name": "codex-worker",
                        "title": "Codex Worker",
                        "version": "2.0.0",
                    }
                },
                timeout=30.0,
            )
            send_json({"jsonrpc": "2.0", "method": "initialized"})

            # 2. Resolve sandbox mode & turn policy
            extra_dirs = [str(Path(d).expanduser().resolve()) for d in (getattr(args, "add_dir", []) or [])]
            if args.mode == "read-only":
                sandbox_mode = "read-only"
                sandbox_policy: dict[str, Any] | None = {"type": "readOnly", "networkAccess": False}
            elif args.mode == "workspace-write":
                sandbox_mode = "workspace-write"
                sandbox_policy = (
                    {"type": "workspaceWrite", "writableRoots": [str(cwd), *extra_dirs], "networkAccess": False}
                    if extra_dirs
                    else None
                )
            elif args.mode == "full-access":
                sandbox_mode = "danger-full-access"
                sandbox_policy = {"type": "dangerFullAccess"}
            else:
                raise ValueError(f"Unsupported mode: {args.mode}")

            # 3. Start or resume thread
            if args.action == "start":
                thread_params: dict[str, Any] = {
                    "cwd": str(cwd),
                    "approvalPolicy": "never",
                    "sandbox": sandbox_mode,
                }
                if args.model:
                    thread_params["model"] = args.model
                if args.ephemeral:
                    thread_params["ephemeral"] = True
                t_resp = rpc_call("thread/start", thread_params, timeout=30.0)
                tid = extract_thread_id(t_resp)
                if not tid:
                    raise _RpcError(f"thread/start did not return thread.id: {t_resp}")
                with state_lock:
                    state["thread_id"] = tid
            else:
                thread_params = {
                    "threadId": args.thread_id,
                    "cwd": str(cwd),
                    "approvalPolicy": "never",
                    "sandbox": sandbox_mode,
                }
                if args.model:
                    thread_params["model"] = args.model
                t_resp = rpc_call("thread/resume", thread_params, timeout=30.0)
                tid = extract_thread_id(t_resp) or args.thread_id
                with state_lock:
                    state["thread_id"] = tid

            write_live(proc.pid)

            # 4. Start turn
            turn_params: dict[str, Any] = {
                "threadId": tid,
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "input": [{"type": "text", "text": prompt_text}],
            }
            if args.model:
                turn_params["model"] = args.model
            if args.effort:
                turn_params["effort"] = args.effort
            if sandbox_policy is not None:
                turn_params["sandboxPolicy"] = sandbox_policy
            if schema_obj is not None:
                turn_params["outputSchema"] = schema_obj

            turn_resp = rpc_call("turn/start", turn_params, timeout=30.0)
            turn_obj = turn_resp.get("turn") if isinstance(turn_resp.get("turn"), dict) else {}
            turn_id = turn_obj.get("id")
            with state_lock:
                if isinstance(turn_id, str) and turn_id:
                    state["turn_id"] = turn_id
            write_live(proc.pid)

            # 5. Wait for turn completion (zero polling!)
            timeout = args.timeout if args.timeout and args.timeout > 0 else None
            if not turn_done_event.wait(timeout=timeout):
                with state_lock:
                    state["timed_out"] = True
                    active_tid = state["thread_id"]
                    active_turn = state["turn_id"]
                if active_tid and active_turn:
                    try:
                        rpc_call("turn/interrupt", {"threadId": active_tid, "turnId": active_turn}, timeout=5.0)
                        turn_done_event.wait(timeout=5.0)
                    except _RpcError:
                        pass
        except _RpcError as exc:
            with state_lock:
                state["error_events"].append({"type": "rpc_error", "code": exc.code, "message": str(exc)})
                if "already has an active writer" in str(exc).lower():
                    state["active_writer_locked"] = True
        finally:
            stop_control_event.set()
            if control_thread is not None:
                control_thread.join(timeout=2)
            with control_workers_lock:
                in_flight = list(control_workers)
            for worker in in_flight:
                worker.join(timeout=2)
            for pattern in ("req-*.json", "proc-*.json"):
                for leftover in control_dir.glob(pattern):
                    try:
                        leftover.unlink()
                    except OSError:
                        pass

            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                _terminate_process_group(proc, grace_seconds=3.0)
            reader.join(timeout=5)
            events_f.close()

    err_tail = tail_text(stderr_path)
    with state_lock:
        combined_err = (err_tail + "\n" + json.dumps(state["error_events"], ensure_ascii=False)).lower()
        if "already has an active writer" in combined_err:
            state["active_writer_locked"] = True

        if state["network_aborted"]:
            state["status"] = "network_error"
            state["exit_code"] = 3
        elif state["timed_out"]:
            state["status"] = "timeout"
            state["exit_code"] = 1
        elif state["active_writer_locked"]:
            state["status"] = "locked_by_desktop"
            state["exit_code"] = 4
        elif state["turn_status"] == "interrupted" or state["interrupted"]:
            state["status"] = "interrupted"
            state["exit_code"] = 5
        elif state["turn_status"] == "completed":
            state["status"] = "ok"
            state["exit_code"] = 0
        else:
            state["status"] = "error"
            state["exit_code"] = proc.returncode if proc.returncode not in (None, 0) else 1

        report_text = state["last_agent_message"].strip()
        if not report_text and state["delta_buffers"]:
            report_text = list(state["delta_buffers"].values())[-1].strip()
    if not report_text:
        report_text = extract_last_message_from_events(events_path)
    if report_text:
        report_path.write_text(report_text + "\n", encoding="utf-8")
    state["report_text"] = report_text
    return state


def run_codex(args: argparse.Namespace) -> int:
    codex_bin = find_codex_bin(args.codex_bin)
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise FileNotFoundError(f"Target working directory does not exist: {cwd}")

    if args.backend == "app-server" and args.worktree:
        raise ValueError(
            "--worktree is only supported with --backend exec "
            "(codex app-server does not create managed worktrees). "
            "Use --backend exec --worktree, or resume an existing worktree via --cwd <worktree_path>."
        )

    schema_path, schema_obj = resolve_output_schema(args.output_schema, args.receipt)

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
        cmd = build_command(args, codex_bin, cwd, placeholder_report, schema_path)
        print("=== CODEX DRY RUN ===")
        print(f"codex_bin: {codex_bin}")
        print(f"action: {args.action}")
        print(f"backend: {args.backend}")
        print(f"cwd: {cwd}")
        print(f"mode: {args.mode}")
        print(f"model: {model_label}")
        print(f"effort: {effort_label}")
        if schema_path is not None:
            print(f"output_schema: {schema_path}")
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
    receipt_path = run_dir / "receipt.json"
    meta_path = run_dir / "meta.json"
    live_path = run_dir / "live.json"

    prompt_path.write_text(prompt_text + "\n", encoding="utf-8")

    cmd = build_command(args, codex_bin, cwd, report_path, schema_path)
    display_cmd = shlex.join(cmd)
    start_time = time.monotonic()

    if args.backend == "app-server":
        state = _run_app_server_backend(
            args=args,
            cmd=cmd,
            cwd=cwd,
            prompt_text=prompt_text,
            run_dir=run_dir,
            job_id=job_id,
            events_path=events_path,
            stderr_path=stderr_path,
            report_path=report_path,
            live_path=live_path,
            schema_obj=schema_obj,
        )
    else:
        state = _run_exec_backend(
            args=args,
            cmd=cmd,
            cwd=cwd,
            prompt_text=prompt_text,
            run_dir=run_dir,
            events_path=events_path,
            stderr_path=stderr_path,
            report_path=report_path,
            live_path=live_path,
        )

    elapsed = round(time.monotonic() - start_time, 2)
    status = state["status"]
    exit_code = state["exit_code"]
    report_text = state["report_text"]
    err_tail = tail_text(stderr_path)

    receipt_valid: bool | None = None
    saved_receipt_path: str | None = None
    if schema_path is not None:
        parsed = extract_receipt_json(report_text)
        if parsed is not None:
            receipt_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            receipt_valid = True
            saved_receipt_path = str(receipt_path)
        else:
            receipt_valid = False

    open_cmd = f'open "codex://threads/{state["thread_id"]}"' if state["thread_id"] else None

    meta = {
        "action": args.action,
        "backend": args.backend,
        "status": status,
        "exit_code": exit_code,
        "timed_out": state["timed_out"],
        "interrupted": state["interrupted"],
        "network_aborted": state["network_aborted"],
        "active_writer_locked": state["active_writer_locked"],
        "codex_bin": codex_bin,
        "mode": args.mode,
        "model": args.model,
        "effort": args.effort,
        "cwd": str(cwd),
        "thread_id": state["thread_id"],
        "turn_id": state.get("turn_id"),
        "steers_sent": state.get("steers_sent", 0),
        "open_cmd": open_cmd,
        "watch_script": str(state["watch_script"]) if state.get("watch_script") else None,
        "elapsed_seconds": elapsed,
        "events_count": state["events_count"],
        "usage": state["usage"],
        "output_schema": str(schema_path) if schema_path else None,
        "receipt_valid": receipt_valid,
        "receipt_path": saved_receipt_path,
        "command": display_cmd,
        "run_dir": str(run_dir),
        "prompt_path": str(prompt_path),
        "report_path": str(report_path),
        "events_path": str(events_path),
        "stderr_path": str(stderr_path),
        "report_bytes": len(report_text.encode("utf-8")),
    }
    _write_json_atomic(meta_path, meta)

    if state["thread_id"] and args.open:
        open_thread_in_desktop(state["thread_id"])

    print("=== CODEX RUN COMPLETE ===")
    print(f"status: {status} (exit_code={exit_code})")
    if state["active_writer_locked"]:
        print(
            "hint: Thread is currently open/locked by ChatGPT/Codex desktop app (active writer). "
            "Switch away from or close this thread in the desktop app, then retry resume."
        )
    print(f"action: {args.action}")
    print(f"backend: {args.backend}")
    print(f"codex_bin: {codex_bin}")
    print(f"mode: {args.mode}")
    print(f"model: {model_label} (effort={effort_label})")
    print(f"cwd: {cwd}")
    print(f"thread_id: {state['thread_id'] or 'unknown'}")
    if state.get("turn_id"):
        print(f"turn_id: {state['turn_id']}")
    if state.get("steers_sent"):
        print(f"steers_sent: {state['steers_sent']}")
    if open_cmd:
        print(f"open_cmd: {open_cmd}")
    print(f"elapsed_seconds: {elapsed}")
    print(f"events_count: {state['events_count']}")
    if state["usage"]:
        print(f"usage: {json.dumps(state['usage'], ensure_ascii=False)}")
    if schema_path is not None:
        print(f"output_schema: {schema_path} (receipt_valid={receipt_valid})")
    if saved_receipt_path:
        print(f"receipt_path: {saved_receipt_path}")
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
    if status == "interrupted":
        return 5
    return exit_code if exit_code and exit_code != 0 else 1


def _resolve_control_dir(run_dir: Path) -> Path:
    meta = _read_json_safe(run_dir / "meta.json")
    if meta is not None:
        raise RuntimeError(
            f"Run already finished (status={meta.get('status')}, run_dir={run_dir}). "
            "Use `resume` for follow-up turns."
        )
    live = _read_json_safe(run_dir / "live.json")
    if not live:
        raise RuntimeError(f"No live.json found in {run_dir}.")
    if not live.get("steerable") or not live.get("control_dir"):
        raise RuntimeError(
            f"Run {run_dir} is not steerable (backend={live.get('backend', 'exec')}). "
            "Launch with `--backend app-server` to enable mid-turn steer/interrupt."
        )
    if not _pid_alive(live.get("wrapper_pid")):
        raise RuntimeError(f"Worker wrapper process is no longer alive for {run_dir}.")
    control_dir = Path(str(live["control_dir"]))
    if not control_dir.is_dir():
        raise RuntimeError(f"Control directory does not exist: {control_dir}")
    return control_dir


def run_status(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=False)
    )
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    meta = _read_json_safe(run_dir / "meta.json")
    if meta is not None:
        summary = {
            "running": False,
            "run_dir": str(run_dir),
            "backend": meta.get("backend", "exec"),
            "steerable": False,
            "status": meta.get("status"),
            "exit_code": meta.get("exit_code"),
            "cwd": meta.get("cwd"),
            "mode": meta.get("mode"),
            "thread_id": meta.get("thread_id"),
            "turn_id": meta.get("turn_id"),
            "steers_sent": meta.get("steers_sent", 0),
            "elapsed_seconds": meta.get("elapsed_seconds"),
            "events_count": meta.get("events_count"),
            "receipt_path": meta.get("receipt_path"),
            "report_path": meta.get("report_path"),
        }
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print("=== CODEX STATUS (DONE) ===")
            for k in (
                "run_dir",
                "backend",
                "status",
                "exit_code",
                "thread_id",
                "turn_id",
                "steers_sent",
                "elapsed_seconds",
                "events_count",
                "receipt_path",
                "report_path",
            ):
                if summary.get(k) is not None:
                    print(f"{k}: {summary[k]}")
        return 0

    live = _read_json_safe(run_dir / "live.json") or {}
    if live.get("steerable") and live.get("control_dir") and _pid_alive(live.get("wrapper_pid")):
        control_dir = Path(str(live["control_dir"]))
        if control_dir.is_dir():
            resp = _send_control_command(control_dir, {"cmd": "status"})
            if args.json:
                print(json.dumps(resp, ensure_ascii=False, indent=2))
            else:
                print("=== CODEX STATUS (RUNNING · STEERABLE) ===")
                for k in (
                    "run_dir",
                    "backend",
                    "mode",
                    "cwd",
                    "thread_id",
                    "turn_id",
                    "current_step",
                    "elapsed_seconds",
                    "events_count",
                    "steers_sent",
                ):
                    if resp.get(k) is not None:
                        print(f"{k}: {resp[k]}")
                if resp.get("changed_files"):
                    print(f"changed_files: {', '.join(resp['changed_files'])}")
                if resp.get("recent_items"):
                    print("recent_items:")
                    for item in resp["recent_items"]:
                        print(f"  - {item}")
            return 0 if resp.get("ok") else 1

    # Fallback read-only status for non-steerable exec runs
    events_path = run_dir / "events.jsonl"
    events_count = 0
    current_step = "等待响应"
    tid = live.get("thread_id")
    if events_path.exists():
        with events_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                events_count += 1
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    if not tid:
                        tid = extract_thread_id(obj)
                    _, hint = format_event_line(obj, "--:--:--")
                    if hint:
                        current_step = hint

    alive = _pid_alive(live.get("wrapper_pid"))
    elapsed = round(max(0.0, time.time() - float(live.get("started_at") or time.time())), 2)
    summary = {
        "running": alive,
        "run_dir": str(run_dir),
        "backend": live.get("backend", "exec"),
        "steerable": False,
        "mode": live.get("mode"),
        "cwd": live.get("cwd"),
        "thread_id": tid,
        "current_step": current_step,
        "elapsed_seconds": elapsed,
        "events_count": events_count,
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        label = "RUNNING" if alive else "EXITED (no meta.json)"
        print(f"=== CODEX STATUS ({label}) ===")
        for k, v in summary.items():
            if v is not None:
                print(f"{k}: {v}")
    return 0


def run_steer(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=True)
    )
    msg = load_prompt(args.message, args.message_file).strip()
    if not msg:
        raise ValueError("Steer message is empty.")
    control_dir = _resolve_control_dir(run_dir)
    resp = _send_control_command(control_dir, {"cmd": "steer", "message": msg})
    if not resp.get("ok"):
        print(f"codex_run.py steer failed: {resp.get('error')}", file=sys.stderr)
        return 1
    print("=== CODEX STEERED ===")
    print(f"run_dir: {run_dir}")
    print(f"thread_id: {resp.get('thread_id')}")
    print(f"turn_id: {resp.get('turn_id')}")
    print(f"steers_sent: {resp.get('steers_sent')}")
    return 0


def run_interrupt(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    run_dir = (
        Path(args.run_dir).expanduser().resolve()
        if args.run_dir
        else find_latest_run_dir(runs_root, active_steerable_only=True)
    )
    control_dir = _resolve_control_dir(run_dir)
    resp = _send_control_command(control_dir, {"cmd": "interrupt"})
    if not resp.get("ok"):
        print(f"codex_run.py interrupt failed: {resp.get('error')}", file=sys.stderr)
        return 1
    print("=== CODEX INTERRUPT REQUESTED ===")
    print(f"run_dir: {run_dir}")
    print(f"thread_id: {resp.get('thread_id')}")
    print(f"turn_id: {resp.get('turn_id')}")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run local Codex CLI non-interactively with zero polling.")
    subparsers = parser.add_subparsers(dest="action", required=True)

    def add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--cwd", default=os.getcwd(), help="Project root working directory for Codex.")
        sub.add_argument("--prompt", default=None, help="Prompt string (or '-' for stdin).")
        sub.add_argument("--prompt-file", default=None, help="Path to UTF-8 markdown/text file containing prompt.")
        sub.add_argument(
            "--backend",
            choices=("exec", "app-server"),
            default=DEFAULT_BACKEND,
            help=(
                "'exec' (default) uses `codex exec` (supports --worktree); "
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
            help="Run Codex in a new managed Git worktree (--backend exec only).",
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
            "--receipt",
            choices=tuple(sorted(RECEIPT_PRESETS.keys())),
            default=None,
            help="Use a bundled structured JSON receipt schema ('review' or 'task') and save receipt.json.",
        )
        sub.add_argument(
            "--output-schema",
            default=None,
            help="Path to a custom JSON Schema file for structured final output (saved as receipt.json).",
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

    p_status = subparsers.add_parser("status", help="Inspect compact status of a running or completed run.")
    p_status.add_argument("--run-dir", default=None, help="Specific run directory (defaults to latest).")
    p_status.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-worker runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_status.add_argument("--json", action="store_true", help="Output status as JSON.")

    p_steer = subparsers.add_parser(
        "steer",
        help="Inject mid-turn steering instructions into a running --backend app-server worker.",
    )
    p_steer.add_argument("--run-dir", default=None, help="Target run directory (defaults to latest steerable run).")
    p_steer.add_argument(
        "--runs-root",
        default=str(DEFAULT_RUNS_ROOT),
        help=f"Root directory of codex-worker runs (default: {DEFAULT_RUNS_ROOT}).",
    )
    p_steer.add_argument("--message", default=None, help="Steering instruction text (or '-' for stdin).")
    p_steer.add_argument("--message-file", default=None, help="Path to UTF-8 file containing steering instruction.")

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
        help=f"Root directory of codex-worker runs (default: {DEFAULT_RUNS_ROOT}).",
    )

    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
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
        return run_codex(args)
    except Exception as exc:
        print(f"codex_run.py error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
