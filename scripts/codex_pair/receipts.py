"""Structured JSON receipt schema validation and review grounding pre-checks."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .common import RECEIPT_PRESETS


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


def _json_matches_type(value: Any, expected_type: str) -> bool:
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "null":
        return value is None
    return True


def _json_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    if isinstance(a, dict) and isinstance(b, dict):
        return set(a.keys()) == set(b.keys()) and all(_json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_equal(x, y) for x, y in zip(a, b))
    return a == b


def validate_json_schema(instance: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a parsed JSON value against a Draft-07 JSON Schema subset (stdlib-only)."""
    errors: list[str] = []

    if "allOf" in schema and isinstance(schema["allOf"], list):
        for sub in schema["allOf"]:
            if isinstance(sub, dict):
                errors.extend(validate_json_schema(instance, sub, path))
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        subs = [s for s in schema["anyOf"] if isinstance(s, dict)]
        if subs and not any(not validate_json_schema(instance, s, path) for s in subs):
            errors.append(f"{path}: value does not match any schema in anyOf")
    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        subs = [s for s in schema["oneOf"] if isinstance(s, dict)]
        matches = sum(1 for s in subs if not validate_json_schema(instance, s, path))
        if subs and matches != 1:
            errors.append(f"{path}: value matched {matches} schemas in oneOf (expected 1)")

    if "const" in schema and not _json_equal(instance, schema["const"]):
        errors.append(f"{path}: expected constant {schema['const']!r}, got {instance!r}")

    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(_json_equal(instance, allowed) for allowed in schema["enum"]):
            errors.append(f"{path}: value {instance!r} is not in enum {schema['enum']!r}")

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _json_matches_type(instance, expected_type):
            errors.append(f"{path}: expected type '{expected_type}', got {type(instance).__name__}")
            return errors
    elif isinstance(expected_type, list):
        allowed_types = [t for t in expected_type if isinstance(t, str)]
        if allowed_types and not any(_json_matches_type(instance, t) for t in allowed_types):
            errors.append(f"{path}: expected one of types {allowed_types}, got {type(instance).__name__}")
            return errors

    if isinstance(instance, str):
        min_len = schema.get("minLength")
        max_len = schema.get("maxLength")
        if isinstance(min_len, int) and len(instance) < min_len:
            errors.append(f"{path}: string length {len(instance)} < minLength {min_len}")
        if isinstance(max_len, int) and len(instance) > max_len:
            errors.append(f"{path}: string length {len(instance)} > maxLength {max_len}")

    if isinstance(instance, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for req in required:
                if isinstance(req, str) and req not in instance:
                    errors.append(f"{path}: missing required property '{req}'")
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        addl = schema.get("additionalProperties", True)
        for key, val in instance.items():
            child_path = f"{path}.{key}"
            if key in props and isinstance(props[key], dict):
                errors.extend(validate_json_schema(val, props[key], child_path))
            elif addl is False:
                errors.append(f"{path}: unexpected additional property '{key}'")
            elif isinstance(addl, dict):
                errors.extend(validate_json_schema(val, addl, child_path))

    elif isinstance(instance, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(instance) < min_items:
            errors.append(f"{path}: array length {len(instance)} < minItems {min_items}")
        if isinstance(max_items, int) and len(instance) > max_items:
            errors.append(f"{path}: array length {len(instance)} > maxItems {max_items}")
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, elem in enumerate(instance):
                errors.extend(validate_json_schema(elem, items_schema, f"{path}[{idx}]"))

    return errors


def _git_exists_at_head(repo_root: Path, rel_path: str) -> bool:
    """Return True if a path existed in Git HEAD (e.g., deleted in working tree)."""
    normalized = rel_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized:
        return False
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "cat-file", "-e", f"HEAD:{normalized}"],
            capture_output=True,
            timeout=5,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _git_toplevel(cwd: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    raw = res.stdout.strip()
    return Path(raw).resolve() if raw else None


def ground_review_receipt(receipt: Any, cwd: Path) -> dict[str, Any] | None:
    """Zero-token local grounding check for review findings (file existence & line bounds)."""
    if not isinstance(receipt, dict) or not isinstance(receipt.get("findings"), list):
        return None

    findings = receipt["findings"]
    cwd_resolved = cwd.resolve()
    repo_root = _git_toplevel(cwd_resolved)
    line_count_cache: dict[Path, int] = {}

    warnings: list[str] = []
    checked = 0
    deleted_in_tree = 0

    for idx, finding in enumerate(findings):
        if not isinstance(finding, dict):
            continue
        checked += 1
        fid = str(finding.get("id") or f"findings[{idx}]")
        raw_file = str(finding.get("file") or "").strip()
        line = finding.get("line")
        end_line = finding.get("end_line")

        if not raw_file:
            warnings.append(f"{fid}: empty file path")
            continue

        target_path: Path | None = None
        raw_p = Path(raw_file).expanduser()
        candidates: list[Path] = []
        if raw_p.is_absolute():
            candidates.append(raw_p)
        else:
            candidates.append(cwd_resolved / raw_p)
            if repo_root is not None and os.path.normcase(str(repo_root)) != os.path.normcase(str(cwd_resolved)):
                candidates.append(repo_root / raw_p)

        for cand in candidates:
            if cand.is_file():
                target_path = cand.resolve()
                break

        if target_path is None:
            if repo_root is not None and not raw_p.is_absolute():
                rel_for_git = raw_file.replace("\\", "/")
                if os.path.normcase(str(cwd_resolved)) != os.path.normcase(str(repo_root)):
                    try:
                        rel_for_git = (cwd_resolved / raw_p).relative_to(repo_root).as_posix()
                    except ValueError:
                        rel_for_git = raw_file.replace("\\", "/")
                if _git_exists_at_head(repo_root, rel_for_git) or _git_exists_at_head(repo_root, raw_file):
                    deleted_in_tree += 1
                    continue
            warnings.append(f"{fid}: cited file not found on disk: {raw_file}")
            continue

        if target_path not in line_count_cache:
            try:
                content = target_path.read_text(encoding="utf-8", errors="replace")
                line_count_cache[target_path] = len(content.splitlines())
            except OSError as exc:
                warnings.append(f"{fid}: failed reading {raw_file}: {exc}")
                continue

        total_lines = line_count_cache[target_path]
        line_int = line if isinstance(line, int) and not isinstance(line, bool) else None
        end_line_int = end_line if isinstance(end_line, int) and not isinstance(end_line, bool) else None

        if line_int is not None:
            if line_int < 1 or (total_lines > 0 and line_int > total_lines) or (total_lines == 0 and line_int > 1):
                warnings.append(f"{fid}: line {line_int} out of range for {raw_file} (file has {total_lines} lines)")
        if end_line_int is not None:
            if end_line_int < 1 or (total_lines > 0 and end_line_int > total_lines) or (total_lines == 0 and end_line_int > 1):
                warnings.append(
                    f"{fid}: end_line {end_line_int} out of range for {raw_file} (file has {total_lines} lines)"
                )
            elif line_int is not None and end_line_int < line_int:
                warnings.append(f"{fid}: end_line ({end_line_int}) < line ({line_int}) in {raw_file}")

    return {
        "checked_findings": checked,
        "deleted_in_tree": deleted_in_tree,
        "passed": len(warnings) == 0,
        "warnings": warnings,
    }
