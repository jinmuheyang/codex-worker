"""Git helpers: wrapper-managed worktrees, automatic diff summaries, and worktree inspection."""

from __future__ import annotations

import ntpath
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from .common import _is_run_dir, _pid_alive, _read_json_safe, _run_sort_key


def _normalize_path_key(path: str | Path) -> str:
    """Return a platform-normalized comparison key for filesystem paths."""
    raw = str(path)
    try:
        resolved = str(Path(raw).resolve())
    except OSError:
        resolved = raw
    if sys.platform == "win32":
        return ntpath.normcase(ntpath.normpath(resolved))
    return os.path.normcase(os.path.normpath(resolved))


def _normalize_match_text(text: str) -> str:
    # Collapse JSON-escaped backslashes (e.g. `C:\\dir\\wt`) and mixed slashes uniformly.
    unified = re.sub(r"[\\/]+", "/", text)
    return unified.lower() if sys.platform == "win32" else unified


def git_repo_root(cwd: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    raw = res.stdout.strip()
    return Path(raw).resolve() if raw else None


def git_rev_parse_head(cwd: Path) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    return sha or None


def list_git_worktrees(cwd: Path) -> dict[str, dict[str, str]]:
    """Parse `git worktree list --porcelain` into {normalized_path_key: {path, head, branch}}."""
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if res.returncode != 0:
        return {}

    worktrees: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}

    def _flush() -> None:
        raw_path = current.get("path")
        if raw_path:
            try:
                norm = str(Path(raw_path).resolve())
            except OSError:
                norm = raw_path
            key = _normalize_path_key(norm)
            worktrees[key] = {
                "path": norm,
                "head": current.get("head", ""),
                "branch": current.get("branch", ""),
            }

    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            _flush()
            current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].strip()
    _flush()
    return worktrees


def create_managed_worktree(
    cwd: Path,
    worktrees_root: Path,
    run_name: str,
) -> dict[str, str]:
    """Create a deterministic detached Git worktree from current HEAD for isolated execution."""
    resolved_cwd = cwd.resolve()
    repo_root = git_repo_root(resolved_cwd)
    if repo_root is None:
        raise ValueError(f"--worktree requires --cwd to be inside a Git repository: {resolved_cwd}")

    base_head = git_rev_parse_head(repo_root)
    if not base_head:
        raise ValueError(
            f"--worktree requires at least one commit (HEAD) in Git repository: {repo_root}"
        )

    try:
        rel_subdir = resolved_cwd.relative_to(repo_root)
    except ValueError:
        rel_subdir = Path(".")

    wt_parent = worktrees_root.expanduser().resolve() / run_name
    wt_parent.mkdir(parents=True, exist_ok=True)
    wt_path = wt_parent / repo_root.name

    res = subprocess.run(
        ["git", "-C", str(repo_root), "worktree", "add", "--detach", str(wt_path), base_head],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"Failed creating managed Git worktree at {wt_path}: {err}")

    wt_resolved = wt_path.resolve()
    effective_cwd = (wt_resolved / rel_subdir).resolve() if str(rel_subdir) != "." else wt_resolved
    if not effective_cwd.is_dir():
        effective_cwd = wt_resolved
    wt_head = git_rev_parse_head(wt_resolved) or base_head

    return {
        "repo_root": str(repo_root),
        "worktree_path": str(wt_resolved),
        "effective_cwd": str(effective_cwd),
        "base_head": base_head,
        "worktree_head": wt_head,
    }


def remove_managed_worktree(repo_root: str | Path, worktree_path: str | Path, *, force: bool = False) -> bool:
    """Cleanly remove a managed Git worktree via `git worktree remove` + `prune`."""
    repo = Path(repo_root)
    wt = Path(worktree_path)
    if not repo.is_dir():
        return False
    cmd = ["git", "-C", str(repo), "worktree", "remove"]
    if force:
        cmd.append("--force")
    cmd.append(str(wt))
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "prune"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    # Remove empty parent run_name directory under worktrees_root if empty
    try:
        if wt.parent.is_dir() and not any(wt.parent.iterdir()):
            wt.parent.rmdir()
    except OSError:
        pass
    return res.returncode == 0


def detect_created_worktree(
    pre_worktrees: dict[str, dict[str, str]],
    post_worktrees: dict[str, dict[str, str]],
    cwd: Path,
    events_path: Path,
    report_text: str,
) -> tuple[str | None, str | None, list[str]]:
    """Identify a Git worktree created externally by diffing `git worktree list`."""
    pre_keys = {_normalize_path_key(k) for k in pre_worktrees}
    new_entries = [
        (info.get("path") or k, info)
        for k, info in post_worktrees.items()
        if _normalize_path_key(k) not in pre_keys
    ]
    new_paths = [p for p, _ in new_entries]
    if len(new_entries) == 1:
        wt, info = new_entries[0]
        return wt, info.get("head") or None, new_paths

    events_text = ""
    if events_path.exists():
        try:
            events_text = events_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            events_text = ""
    haystack_norm = _normalize_match_text(events_text + "\n" + (report_text or ""))

    if len(new_entries) > 1:
        matched = [(p, info) for p, info in new_entries if _normalize_match_text(p) in haystack_norm]
        if len(matched) == 1:
            wt, info = matched[0]
            return wt, info.get("head") or None, new_paths
        return None, None, new_paths

    resolved_cwd_key = _normalize_path_key(cwd)
    existing_others = [
        (info.get("path") or k, info)
        for k, info in post_worktrees.items()
        if _normalize_path_key(k) != resolved_cwd_key
        and _normalize_match_text(info.get("path") or k) in haystack_norm
    ]
    if len(existing_others) == 1:
        wt, info = existing_others[0]
        return wt, info.get("head") or None, [p for p, _ in existing_others]
    return None, None, []


def collect_git_diff_summary(
    target_dir: Path,
    *,
    base_head: str | None = None,
    max_files: int = 30,
) -> dict[str, Any] | None:
    """Capture actual Git working-tree status, diff --stat, and HEAD drift for verification."""
    repo_root = git_repo_root(target_dir)
    if repo_root is None:
        return None

    current_head = git_rev_parse_head(target_dir)
    try:
        st_res = subprocess.run(
            ["git", "-C", str(target_dir), "status", "--short", "--untracked-files=normal"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if st_res.returncode != 0:
        return None

    status_lines = [line.rstrip() for line in st_res.stdout.splitlines() if line.strip()]
    untracked = [line for line in status_lines if line.startswith("?? ")]
    tracked = [line for line in status_lines if not line.startswith("?? ")]

    diff_stat = ""
    try:
        d_res = subprocess.run(
            ["git", "-C", str(target_dir), "diff", "--stat"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if d_res.returncode == 0 and d_res.stdout.strip():
            diff_stat = d_res.stdout.strip()
        c_res = subprocess.run(
            ["git", "-C", str(target_dir), "diff", "--cached", "--stat"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if c_res.returncode == 0 and c_res.stdout.strip():
            staged_block = "[staged]\n" + c_res.stdout.strip()
            diff_stat = (diff_stat + "\n" + staged_block).strip() if diff_stat else staged_block
    except (OSError, subprocess.TimeoutExpired):
        pass

    head_changed = bool(base_head and current_head and current_head != base_head)
    commit_stat = ""
    if head_changed and base_head and current_head:
        try:
            hd_res = subprocess.run(
                ["git", "-C", str(target_dir), "diff", "--stat", f"{base_head}..{current_head}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            if hd_res.returncode == 0 and hd_res.stdout.strip():
                commit_stat = hd_res.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass

    return {
        "repo_root": str(repo_root),
        "head": current_head,
        "head_changed": head_changed,
        "dirty": bool(status_lines),
        "tracked_count": len(tracked),
        "untracked_count": len(untracked),
        "status_lines": status_lines[:max_files],
        "status_truncated": max(0, len(status_lines) - max_files),
        "diff_stat": diff_stat,
        "commit_stat": commit_stat,
    }


def inspect_tracked_worktrees(runs_root: Path) -> list[dict[str, Any]]:
    """Inspect all Git worktrees recorded across runs under runs_root."""
    if not runs_root.is_dir():
        return []

    dirs = [p for p in runs_root.iterdir() if _is_run_dir(p)]
    dirs.sort(key=_run_sort_key, reverse=True)

    seen_paths: set[str] = set()
    entries: list[dict[str, Any]] = []
    repo_wt_cache: dict[str, dict[str, dict[str, str]]] = {}

    for d in dirs:
        meta = _read_json_safe(d / "meta.json")
        live = _read_json_safe(d / "live.json") or {}
        wt_path_str = (meta or {}).get("worktree_path") or live.get("worktree_path")
        if not isinstance(wt_path_str, str) or not wt_path_str.strip():
            continue
        wt_key = _normalize_path_key(wt_path_str)
        if wt_key in seen_paths:
            continue
        seen_paths.add(wt_key)

        wt_path = Path(wt_path_str)
        exists = wt_path.is_dir()
        repo_root_str = (meta or {}).get("worktree_repo_root") or live.get("worktree_repo_root")
        if not repo_root_str:
            orig_cwd = (meta or {}).get("cwd") or live.get("cwd")
            if isinstance(orig_cwd, str) and Path(orig_cwd).is_dir():
                rr = git_repo_root(Path(orig_cwd))
                if rr is not None:
                    repo_root_str = str(rr)

        registered = False
        if isinstance(repo_root_str, str) and Path(repo_root_str).is_dir():
            repo_key = _normalize_path_key(repo_root_str)
            if repo_key not in repo_wt_cache:
                repo_wt_cache[repo_key] = list_git_worktrees(Path(repo_root_str))
            norm_wt_key = _normalize_path_key(wt_path) if exists else wt_key
            registered = norm_wt_key in repo_wt_cache[repo_key]

        running = meta is None and _pid_alive(live.get("wrapper_pid"))
        base_head = (meta or {}).get("base_head") or live.get("base_head")
        diff_info = collect_git_diff_summary(wt_path, base_head=base_head) if exists else None

        entries.append(
            {
                "run_name": d.name,
                "run_dir": str(d),
                "run_status": (meta or {}).get("status") or ("running" if running else "orphaned"),
                "running": running,
                "managed": bool((meta or {}).get("worktree_managed", live.get("worktree_managed", False))),
                "repo_root": repo_root_str,
                "worktree_path": wt_path_str,
                "exists": exists,
                "registered": registered,
                "dirty": bool(diff_info and diff_info["dirty"]),
                "head_changed": bool(diff_info and diff_info["head_changed"]),
                "tracked_count": diff_info["tracked_count"] if diff_info else 0,
                "untracked_count": diff_info["untracked_count"] if diff_info else 0,
                "base_head": base_head,
                "head": diff_info["head"] if diff_info else None,
            }
        )

    return entries
