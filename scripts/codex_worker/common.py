"""Shared constants, atomic I/O, process helpers, validation, and CLI discovery."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_MODE = "workspace-write"
DEFAULT_BACKEND = "exec"
DEFAULT_TIMEOUT_SECONDS = 21600  # 6 hours
DEFAULT_IDLE_TIMEOUT_SECONDS = 0.0  # 0 = disabled
DEFAULT_MAX_INLINE_BYTES = 45000
DEFAULT_RUNS_ROOT = Path.home() / ".gemini" / "codex-worker-runs"
DEFAULT_WORKTREES_ROOT = Path.home() / ".gemini" / "codex-worker-worktrees"

SKILL_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_ENTRYPOINT = Path(__file__).resolve().parent.parent / "codex_run.py"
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

_RUN_DIR_RE = re.compile(r"^(\d{8}-\d{6})-[0-9a-f]{6,}$")


def _is_executable_file(path: str | Path) -> bool:
    p = Path(path).expanduser()
    return p.is_file() and os.access(p, os.X_OK)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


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


def _is_run_dir(path: Path) -> bool:
    if path.is_symlink() or not path.is_dir():
        return False
    if _RUN_DIR_RE.match(path.name):
        return True
    return any((path / marker).exists() for marker in ("meta.json", "live.json", "events.jsonl", "prompt.md"))


def _run_started_timestamp(path: Path) -> float:
    live = _read_json_safe(path / "live.json")
    if live and isinstance(live.get("started_at"), (int, float)):
        return float(live["started_at"])
    m = _RUN_DIR_RE.match(path.name)
    if m:
        try:
            return dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").timestamp()
        except ValueError:
            pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _run_sort_key(path: Path) -> tuple[float, str]:
    return (_run_started_timestamp(path), path.name)


def find_latest_run_dir(runs_root: Path, *, active_steerable_only: bool = False) -> Path:
    if not runs_root.is_dir():
        raise FileNotFoundError(f"Runs directory does not exist: {runs_root}")
    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    if not dirs:
        raise FileNotFoundError(f"No run directories found under: {runs_root}")
    dirs.sort(key=_run_sort_key, reverse=True)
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


def resolve_images(images: list[str] | None) -> list[Path]:
    """Resolve and verify local image paths passed via --image."""
    resolved: list[Path] = []
    for raw in images or []:
        p = Path(raw).expanduser().resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Image file does not exist: {p}")
        resolved.append(p)
    return resolved


def validate_config_overrides(overrides: list[str] | None) -> list[str]:
    """Validate repeatable -c/--config key=value overrides."""
    cleaned: list[str] = []
    for raw in overrides or []:
        item = str(raw).strip()
        if not item or "=" not in item:
            raise ValueError(f"Invalid --config override (expected key=value): {raw!r}")
        key, _ = item.split("=", 1)
        if not key.strip():
            raise ValueError(f"Invalid --config override (empty key): {raw!r}")
        cleaned.append(item)
    return cleaned


def truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate text safely to at most max_bytes UTF-8 bytes without splitting code points."""
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def tail_text(path: Path, max_chars: int = 3000) -> str:
    if not path.exists():
        return ""
    data = path.read_text(encoding="utf-8", errors="replace")
    if len(data) <= max_chars:
        return data.strip()
    return "...(truncated)...\n" + data[-max_chars:].strip()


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


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                pass
    return total


def _format_bytes(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"
