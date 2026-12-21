"""TOML config parsing (Python 3.9+ stdlib fallback) and HTTPS network preflight."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    import tomllib  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted `#` comment from a single TOML line."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx]
    return line


def _split_toml_path(raw: str) -> list[str]:
    """Split a dotted TOML key or table path, honoring quoted segments."""
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    escaped = False
    for ch in raw.strip():
        if quote == '"':
            if escaped:
                buf.append(ch)
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                quote = None
            else:
                buf.append(ch)
        elif quote == "'":
            if ch == "'":
                quote = None
            else:
                buf.append(ch)
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ".":
                seg = "".join(buf).strip()
                if seg:
                    parts.append(seg)
                buf = []
            else:
                buf.append(ch)
    seg = "".join(buf).strip()
    if seg:
        parts.append(seg)
    return parts


def _split_key_value(line: str) -> tuple[str, str] | None:
    """Split a TOML `key = value` line at the first unquoted `=`."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "=":
                return line[:idx].strip(), line[idx + 1 :].strip()
    return None


def _parse_toml_scalar_fallback(raw_val: str) -> Any:
    """Parse common TOML scalar literals without external libraries."""
    val = raw_val.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return val[1:-1]
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    lower = val.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False
    cleaned_num = val.replace("_", "")
    try:
        return int(cleaned_num, 0)
    except ValueError:
        pass
    try:
        return float(cleaned_num)
    except ValueError:
        pass
    if len(val) >= 2 and val[0] == "[" and val[-1] == "]":
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        quote: str | None = None
        escaped = False
        for ch in inner:
            if quote == '"':
                buf.append(ch)
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    quote = None
            elif quote == "'":
                buf.append(ch)
                if ch == "'":
                    quote = None
            else:
                if ch in ('"', "'"):
                    quote = ch
                    buf.append(ch)
                elif ch == ",":
                    part = "".join(buf).strip()
                    if part:
                        items.append(_parse_toml_scalar_fallback(part))
                    buf = []
                else:
                    buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_scalar_fallback(tail))
        return items
    return val


def _parse_toml_scalar(raw_val: str) -> Any:
    val = raw_val.strip()
    if tomllib is not None:
        try:
            parsed = tomllib.loads(f"v = {val}")
            if "v" in parsed:
                return parsed["v"]
        except Exception:
            pass
    return _parse_toml_scalar_fallback(val)


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib TOML subset parser for Python < 3.11 (tables, dotted keys, scalars)."""
    root: dict[str, Any] = {}
    current_table: dict[str, Any] = root

    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[[") and line.endswith("]]"):
            # Array of tables: keep current_table detached so keys don't corrupt parent tables
            current_table = {}
            continue
        if line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip()
            parts = _split_toml_path(header)
            if not parts:
                continue
            target = root
            for seg in parts:
                nxt = target.get(seg)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[seg] = nxt
                target = nxt
            current_table = target
            continue

        kv = _split_key_value(line)
        if kv is None:
            continue
        raw_key, raw_val = kv
        key_parts = _split_toml_path(raw_key)
        if not key_parts:
            continue
        target = current_table
        for seg in key_parts[:-1]:
            nxt = target.get(seg)
            if not isinstance(nxt, dict):
                nxt = {}
                target[seg] = nxt
            target = nxt
        target[key_parts[-1]] = _parse_toml_scalar_fallback(raw_val)

    return root


def parse_toml_text(text: str) -> dict[str, Any]:
    """Parse TOML text using stdlib tomllib (3.11+) or the built-in Python 3.9/3.10 fallback."""
    if tomllib is not None:
        parsed = tomllib.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    return _parse_toml_fallback(text)


def resolve_preflight_targets(
    profile: str | None = None,
    config_overrides: list[str] | None = None,
) -> tuple[str, ...]:
    """Resolve HTTPS preflight URLs from active ~/.codex config, profile, -c overrides, or defaults."""
    default_targets = (
        "https://chatgpt.com/backend-api/ps/mcp",
        "https://api.openai.com/v1/models",
    )

    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
    config_path = codex_home / "config.toml"

    provider_name: str | None = None
    providers: dict[str, dict[str, Any]] = {}

    def _merge_cfg(cfg: Any) -> None:
        nonlocal provider_name
        if not isinstance(cfg, dict):
            return
        pname = cfg.get("model_provider")
        if isinstance(pname, str) and pname.strip():
            provider_name = pname.strip()
        provs = cfg.get("model_providers")
        if isinstance(provs, dict):
            for k, v in provs.items():
                if isinstance(k, str) and isinstance(v, dict):
                    merged = dict(providers.get(k, {}))
                    merged.update(v)
                    providers[k] = merged

    base_cfg: Any = None
    if config_path.is_file():
        try:
            base_cfg = parse_toml_text(config_path.read_text(encoding="utf-8"))
        except Exception:
            base_cfg = None
        _merge_cfg(base_cfg)

    if profile:
        # Classic [profiles.<name>] table in config.toml
        if isinstance(base_cfg, dict):
            profiles_tbl = base_cfg.get("profiles")
            if isinstance(profiles_tbl, dict):
                _merge_cfg(profiles_tbl.get(profile))
        # V2 layered $CODEX_HOME/<name>.config.toml
        profile_path = codex_home / f"{profile}.config.toml"
        if profile_path.is_file():
            try:
                _merge_cfg(parse_toml_text(profile_path.read_text(encoding="utf-8")))
            except Exception:
                pass

    for item in config_overrides or []:
        if "=" not in item:
            continue
        k, raw_v = item.split("=", 1)
        key = k.strip()
        parsed_v = _parse_toml_scalar(raw_v)
        if key == "model_provider" and isinstance(parsed_v, str) and parsed_v.strip():
            provider_name = parsed_v.strip()
        elif key.startswith("model_providers.") and key.endswith(".base_url"):
            parts = _split_toml_path(key)
            if len(parts) == 3 and isinstance(parsed_v, str) and parsed_v.strip():
                pname = parts[1].strip("\"'")
                if pname:
                    p_entry = dict(providers.get(pname, {}))
                    p_entry["base_url"] = parsed_v.strip()
                    providers[pname] = p_entry

    base_url: str | None = None
    if provider_name and provider_name in providers:
        candidate = providers[provider_name].get("base_url")
        if isinstance(candidate, str):
            candidate = candidate.strip()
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


def preflight_network_check(
    timeout: float = 5.0,
    profile: str | None = None,
    config_overrides: list[str] | None = None,
) -> tuple[bool, str]:
    """Verify real HTTP(S) reachability to the configured Codex endpoint before spawning Codex."""
    targets = resolve_preflight_targets(profile=profile, config_overrides=config_overrides)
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
