#!/usr/bin/env python3
"""Offline stdlib-only unit and integration tests for scripts/codex_run.py and scripts/codex_pair/."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_ROOT / "scripts" / "codex_run.py"
SCHEMAS_DIR = SKILL_ROOT / "schemas"

_SPEC = importlib.util.spec_from_file_location("codex_run", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
codex_run = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(codex_run)

import codex_pair.config as cp_config  # noqa: E402


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _run_main_captured(argv: list[str]) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        code = codex_run.main(argv)
    return code, stdout_buf.getvalue(), stderr_buf.getvalue()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
    (repo / "obsolete.py").write_text("old = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


class SchemaAndGroundingTests(unittest.TestCase):
    def test_bundled_schemas_are_openai_strict_compatible(self) -> None:
        for name in ("review-receipt.json", "task-receipt.json"):
            schema = json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))
            self.assertEqual(schema.get("type"), "object")
            self.assertIs(schema.get("additionalProperties"), False)
            self.assertEqual(set(schema["properties"].keys()), set(schema["required"]))

        review_schema = json.loads((SCHEMAS_DIR / "review-receipt.json").read_text(encoding="utf-8"))
        finding_schema = review_schema["properties"]["findings"]["items"]
        self.assertIs(finding_schema.get("additionalProperties"), False)
        self.assertEqual(set(finding_schema["properties"].keys()), set(finding_schema["required"]))
        self.assertIn("confidence", finding_schema["properties"])
        self.assertIn("end_line", finding_schema["properties"])

    def test_validate_review_receipt_valid_and_invalid(self) -> None:
        schema = json.loads((SCHEMAS_DIR / "review-receipt.json").read_text(encoding="utf-8"))
        valid_payload = {
            "mode": "adversarial",
            "verdict": "request_changes",
            "summary": "Found one race condition.",
            "findings": [
                {
                    "id": "F-1",
                    "severity": "high",
                    "confidence": "high",
                    "category": "concurrency",
                    "file": "src/worker.py",
                    "line": 42,
                    "end_line": 50,
                    "title": "Unsynchronized write",
                    "evidence": "Shared dict mutated without lock.",
                    "impact": "State corruption under concurrent requests.",
                    "suggested_fix": "Guard writes with state_lock.",
                }
            ],
            "checked_files": ["src/worker.py"],
            "residual_risks": [],
        }
        self.assertEqual(codex_run.validate_json_schema(valid_payload, schema), [])

        bad_payload = json.loads(json.dumps(valid_payload))
        bad_payload["verdict"] = "lgtm"
        bad_payload["extra"] = 123
        del bad_payload["findings"][0]["confidence"]
        bad_payload["findings"][0]["line"] = True  # bool must NOT pass integer check
        errors = codex_run.validate_json_schema(bad_payload, schema)
        joined = "\n".join(errors)
        self.assertIn("$.verdict", joined)
        self.assertIn("unexpected additional property 'extra'", joined)
        self.assertIn("missing required property 'confidence'", joined)
        self.assertIn("$.findings[0].line", joined)

    def test_extract_receipt_json_raw_and_fenced(self) -> None:
        self.assertEqual(codex_run.extract_receipt_json('{"a": 1}'), {"a": 1})
        self.assertEqual(codex_run.extract_receipt_json('```json\n{"a": 2}\n```'), {"a": 2})
        self.assertIsNone(codex_run.extract_receipt_json("plain text report"))

    def test_ground_review_receipt_detects_hallucinations_and_allows_deleted_at_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_git_repo(repo)
            # Delete obsolete.py in working tree so it still exists at HEAD
            (repo / "obsolete.py").unlink()

            good_receipt = {
                "findings": [
                    {"id": "F-1", "file": "src/app.py", "line": 1, "end_line": 3},
                    {"id": "F-2", "file": "obsolete.py", "line": 1, "end_line": 1},
                ]
            }
            res_ok = codex_run.ground_review_receipt(good_receipt, repo)
            assert res_ok is not None
            self.assertTrue(res_ok["passed"])
            self.assertEqual(res_ok["checked_findings"], 2)
            self.assertEqual(res_ok["deleted_in_tree"], 1)
            self.assertEqual(res_ok["warnings"], [])

            bad_receipt = {
                "findings": [
                    {"id": "F-missing", "file": "src/ghost.py", "line": 10, "end_line": 12},
                    {"id": "F-oob", "file": "src/app.py", "line": 99, "end_line": None},
                    {"id": "F-inverted", "file": "src/app.py", "line": 3, "end_line": 1},
                ]
            }
            res_bad = codex_run.ground_review_receipt(bad_receipt, repo)
            assert res_bad is not None
            self.assertFalse(res_bad["passed"])
            joined = "\n".join(res_bad["warnings"])
            self.assertIn("F-missing: cited file not found on disk: src/ghost.py", joined)
            self.assertIn("F-oob: line 99 out of range", joined)
            self.assertIn("F-inverted: end_line (1) < line (3)", joined)


class CommandBuildAndPreflightTests(unittest.TestCase):
    def test_default_roots_use_codex_pair_naming(self) -> None:
        self.assertEqual(codex_run.DEFAULT_RUNS_ROOT.name, "codex-pair-runs")
        self.assertEqual(codex_run.DEFAULT_WORKTREES_ROOT.name, "codex-pair-worktrees")

    def test_build_command_start_resume_fork_trust_and_app_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img1 = tmp_path / "shot1.png"
            img2 = tmp_path / "shot2.png"
            img1.write_bytes(b"png1")
            img2.write_bytes(b"png2")
            report = tmp_path / "report.md"

            # start with --worktree and --trust: wrapper manages worktree, so --worktree is NOT passed to codex CLI
            args = codex_run.parse_args(
                [
                    "start",
                    "--cwd",
                    tmp,
                    "--profile",
                    "fast",
                    "-c",
                    'web_search="live"',
                    "--image",
                    str(img1),
                    "--image",
                    str(img2),
                    "--mode",
                    "read-only",
                    "--model",
                    "gpt-5.4",
                    "--effort",
                    "high",
                    "--worktree",
                    "--trust",
                ]
            )
            images = codex_run.resolve_images(args.image)
            cfgs = codex_run.validate_config_overrides(args.config)
            cmd = codex_run.build_command(args, "/bin/codex", tmp_path, report, None, images=images, config_overrides=cfgs)
            self.assertEqual(cmd[:4], ["/bin/codex", "-p", "fast", "exec"])
            self.assertLess(cmd.index("-i"), cmd.index("--json"))
            self.assertEqual(cmd.count("-i"), 2)
            self.assertIn('web_search="live"', cmd)
            self.assertIn("--trust", cmd)
            self.assertNotIn("--worktree", cmd)
            self.assertEqual(cmd[-1], "-")

            # fork
            fargs = codex_run.parse_args(
                [
                    "fork",
                    "--cwd",
                    tmp,
                    "--thread-id",
                    "src-uuid-123",
                    "--profile",
                    "alt",
                    "-i",
                    str(img1),
                    "--worktree",
                    "--trust",
                ]
            )
            fcmd = codex_run.build_command(
                fargs,
                "/bin/codex",
                tmp_path,
                report,
                None,
                images=[img1.resolve()],
                config_overrides=[],
            )
            self.assertEqual(fcmd[:5], ["/bin/codex", "-p", "alt", "exec", "fork"])
            self.assertLess(fcmd.index("-i"), fcmd.index("--json"))
            self.assertIn("--trust", fcmd)
            self.assertNotIn("--worktree", fcmd)
            self.assertEqual(fcmd[-2:], ["src-uuid-123", "-"])

            # app-server
            aargs = codex_run.parse_args(
                [
                    "start",
                    "--cwd",
                    tmp,
                    "--backend",
                    "app-server",
                    "--profile",
                    "custom",
                    "-c",
                    'model_provider="myprov"',
                ]
            )
            acmd = codex_run.build_command(aargs, "/bin/codex", tmp_path, report, None, config_overrides=aargs.config)
            self.assertEqual(
                acmd,
                ["/bin/codex", "-p", "custom", "app-server", "-c", 'model_provider="myprov"', "--stdio"],
            )

    def test_validation_rejects_bad_flags_and_invalid_combinations(self) -> None:
        with self.assertRaises(ValueError):
            codex_run.validate_config_overrides(["no_equals_sign"])
        with self.assertRaises(ValueError):
            codex_run.validate_config_overrides(["=empty_key"])
        with self.assertRaises(FileNotFoundError):
            codex_run.resolve_images(["/nonexistent/path/image.png"])

        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = _write_executable(Path(tmp) / "fake_codex.sh", "#!/bin/sh\nexit 0\n")

            # resume --worktree must fail upfront
            code, _, err = _run_main_captured(
                [
                    "resume",
                    "--cwd",
                    tmp,
                    "--thread-id",
                    "tid-1",
                    "--worktree",
                    "--codex-bin",
                    str(fake_bin),
                    "--prompt",
                    "hi",
                    "--no-preflight",
                ]
            )
            self.assertEqual(code, 2)
            self.assertIn("--worktree cannot be used with `resume`", err)

            # --trust with app-server must fail upfront
            code, _, err = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    tmp,
                    "--backend",
                    "app-server",
                    "--trust",
                    "--codex-bin",
                    str(fake_bin),
                    "--prompt",
                    "hi",
                    "--no-preflight",
                ]
            )
            self.assertEqual(code, 2)
            self.assertIn("--trust is only supported with --backend exec", err)

            # --worktree outside a Git repo must fail upfront (even on --dry-run)
            code, _, err = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    tmp,
                    "--worktree",
                    "--codex-bin",
                    str(fake_bin),
                    "--dry-run",
                ]
            )
            self.assertEqual(code, 2)
            self.assertIn("--worktree requires --cwd to be inside a Git repository", err)

            # negative --idle-timeout must fail upfront
            code, _, err = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    tmp,
                    "--idle-timeout",
                    "-5",
                    "--codex-bin",
                    str(fake_bin),
                    "--dry-run",
                ]
            )
            self.assertEqual(code, 2)
            self.assertIn("--idle-timeout must be >= 0", err)

    def test_toml_fallback_parser_and_preflight_targets_without_tomllib(self) -> None:
        toml_sample = "\n".join(
            [
                '# top comment',
                'model_provider = "base"  # inline comment',
                'enabled = true',
                'retries = 3',
                'tags = ["a", "b"]',
                '',
                '[model_providers.base]',
                'base_url = "https://base.example/v1" # comment with = and #',
                '',
                '[model_providers."quoted.prov"]',
                "base_url = 'https://quoted.example/v1'",
                '',
                '[profiles.classic]',
                'model_provider = "quoted.prov"',
                '',
                '[[mcp_servers]]',
                'model_provider = "ignored_array_table"',
            ]
        )
        with mock.patch.object(cp_config, "tomllib", None):
            parsed = codex_run.parse_toml_text(toml_sample)
            self.assertEqual(parsed["model_provider"], "base")
            self.assertIs(parsed["enabled"], True)
            self.assertEqual(parsed["retries"], 3)
            self.assertEqual(parsed["tags"], ["a", "b"])
            self.assertEqual(parsed["model_providers"]["base"]["base_url"], "https://base.example/v1")
            self.assertEqual(parsed["model_providers"]["quoted.prov"]["base_url"], "https://quoted.example/v1")
            self.assertEqual(parsed["profiles"]["classic"]["model_provider"], "quoted.prov")

            with tempfile.TemporaryDirectory() as tmp:
                codex_home = Path(tmp)
                (codex_home / "config.toml").write_text(toml_sample + "\n", encoding="utf-8")
                (codex_home / "v2prof.config.toml").write_text(
                    "\n".join(
                        [
                            'model_provider = "v2"',
                            "[model_providers.v2]",
                            'base_url = "https://v2.example/api"',
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )

                with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False):
                    self.assertEqual(
                        codex_run.resolve_preflight_targets()[0],
                        "https://base.example/v1/models",
                    )
                    self.assertEqual(
                        codex_run.resolve_preflight_targets(profile="classic")[0],
                        "https://quoted.example/v1/models",
                    )
                    self.assertEqual(
                        codex_run.resolve_preflight_targets(profile="v2prof")[0],
                        "https://v2.example/api/models",
                    )
                    self.assertEqual(
                        codex_run.resolve_preflight_targets(
                            profile="v2prof",
                            config_overrides=[
                                'model_provider="cli"',
                                'model_providers.cli.base_url="https://cli.example/v1"',
                            ],
                        )[0],
                        "https://cli.example/v1/models",
                    )


class ExecBackendIntegrationTests(unittest.TestCase):
    def _make_fake_exec_codex(self, tmp_path: Path, script_body: str, name: str = "fake_codex.py") -> Path:
        return _write_executable(
            tmp_path / name,
            f"#!{sys.executable}\n" + script_body,
        )

    def test_exec_valid_and_invalid_receipt_and_review_grounding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            _init_git_repo(repo)
            fake_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, os, sys
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
payload = os.environ["FAKE_PAYLOAD"]
print(json.dumps({"type": "thread.started", "thread_id": "thr-receipt-1"}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 25}}), flush=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write(payload)
""",
            )

            valid_task = json.dumps(
                {
                    "status": "completed",
                    "summary": "All done",
                    "cwd": str(repo),
                    "base_head": None,
                    "changed_files": ["src/app.py"],
                    "verification": [{"command": "pytest", "passed": True, "summary": "1 passed"}],
                    "open_issues": [],
                }
            )
            run_ok = tmp_path / "run_ok"
            with mock.patch.dict(os.environ, {"FAKE_PAYLOAD": valid_task}):
                code, out, _ = _run_main_captured(
                    [
                        "start",
                        "--cwd",
                        str(repo),
                        "--codex-bin",
                        str(fake_bin),
                        "--prompt",
                        "do task",
                        "--receipt",
                        "task",
                        "--no-preflight",
                        "--run-dir",
                        str(run_ok),
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("receipt_valid=True", out)
            meta = json.loads((run_ok / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["receipt_valid"])
            self.assertEqual(meta["receipt_errors"], [])
            self.assertTrue((run_ok / "receipt.json").is_file())

            # Review receipt with one hallucinated path surfaces grounding_warnings in stdout & meta.json
            review_payload = json.dumps(
                {
                    "mode": "adversarial",
                    "verdict": "request_changes",
                    "summary": "Checked repo",
                    "findings": [
                        {
                            "id": "F-1",
                            "severity": "high",
                            "confidence": "high",
                            "category": "bug",
                            "file": "src/app.py",
                            "line": 2,
                            "end_line": 3,
                            "title": "Valid ref",
                            "evidence": "b = 2",
                            "impact": "test",
                            "suggested_fix": "fix",
                        },
                        {
                            "id": "F-2",
                            "severity": "medium",
                            "confidence": "low",
                            "category": "bug",
                            "file": "src/nonexistent.py",
                            "line": 1,
                            "end_line": 2,
                            "title": "Hallucinated file",
                            "evidence": "none",
                            "impact": "none",
                            "suggested_fix": "none",
                        },
                    ],
                    "checked_files": ["src/app.py"],
                    "residual_risks": [],
                }
            )
            run_rev = tmp_path / "run_rev"
            with mock.patch.dict(os.environ, {"FAKE_PAYLOAD": review_payload}):
                code, out, _ = _run_main_captured(
                    [
                        "start",
                        "--cwd",
                        str(repo),
                        "--mode",
                        "read-only",
                        "--codex-bin",
                        str(fake_bin),
                        "--prompt",
                        "review",
                        "--receipt",
                        "review",
                        "--no-preflight",
                        "--run-dir",
                        str(run_rev),
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("receipt_valid=True", out)
            self.assertIn("grounding_warnings (1):", out)
            self.assertIn("src/nonexistent.py", out)
            self.assertNotIn("=== GIT DIFF SUMMARY ===", out)
            rev_meta = json.loads((run_rev / "meta.json").read_text(encoding="utf-8"))
            self.assertFalse(rev_meta["grounding"]["passed"])
            self.assertEqual(len(rev_meta["grounding"]["warnings"]), 1)

            # Schema-invalid JSON must set receipt_valid=False and NOT save receipt.json
            run_bad = tmp_path / "run_bad"
            with mock.patch.dict(os.environ, {"FAKE_PAYLOAD": '{"status": "completed"}'}):
                code, out, _ = _run_main_captured(
                    [
                        "start",
                        "--cwd",
                        str(repo),
                        "--codex-bin",
                        str(fake_bin),
                        "--prompt",
                        "do task",
                        "--receipt",
                        "task",
                        "--no-preflight",
                        "--run-dir",
                        str(run_bad),
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("receipt_valid=False", out)
            self.assertIn("receipt_errors:", out)
            bad_meta = json.loads((run_bad / "meta.json").read_text(encoding="utf-8"))
            self.assertFalse(bad_meta["receipt_valid"])
            self.assertTrue(len(bad_meta["receipt_errors"]) >= 1)
            self.assertFalse((run_bad / "receipt.json").exists())

    def test_exec_fork_captures_new_thread_id_and_source_thread_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, sys
args = sys.argv[1:]
assert args[0] == "exec" and args[1] == "fork", args
out_path = args[args.index("-o") + 1]
print(json.dumps({"type": "thread.started", "thread_id": "new-forked-uuid"}), flush=True)
print(json.dumps({"type": "turn.completed"}), flush=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write("Forked ok")
""",
            )
            run_dir = tmp_path / "run_fork"
            code, out, _ = _run_main_captured(
                [
                    "fork",
                    "--cwd",
                    str(tmp_path),
                    "--thread-id",
                    "old-source-uuid",
                    "--codex-bin",
                    str(fake_bin),
                    "--prompt",
                    "try branch B",
                    "--no-preflight",
                    "--run-dir",
                    str(run_dir),
                ]
            )
            self.assertEqual(code, 0)
            self.assertIn("source_thread_id: old-source-uuid", out)
            self.assertIn("thread_id: new-forked-uuid", out)
            meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["source_thread_id"], "old-source-uuid")
            self.assertEqual(meta["thread_id"], "new-forked-uuid")

    def test_exec_locked_by_desktop_and_startup_network_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            locked_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import sys
sys.stderr.write("Error: thread already has an active writer\\n")
sys.exit(1)
""",
                name="fake_locked.py",
            )
            code, out, _ = _run_main_captured(
                [
                    "resume",
                    "--cwd",
                    str(tmp_path),
                    "--thread-id",
                    "tid-lock",
                    "--codex-bin",
                    str(locked_bin),
                    "--prompt",
                    "continue",
                    "--no-preflight",
                    "--run-dir",
                    str(tmp_path / "run_lock"),
                ]
            )
            self.assertEqual(code, 4)
            self.assertIn("status: locked_by_desktop", out)

            net_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, time
for i in range(5):
    print(json.dumps({"type": "error", "message": f"Reconnecting... attempt {i+1}"}), flush=True)
    time.sleep(0.05)
time.sleep(5)
""",
                name="fake_net.py",
            )
            code, out, _ = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    str(tmp_path),
                    "--codex-bin",
                    str(net_bin),
                    "--prompt",
                    "hello",
                    "--no-preflight",
                    "--run-dir",
                    str(tmp_path / "run_net"),
                ]
            )
            self.assertEqual(code, 3)
            self.assertIn("status: network_error", out)

    def test_exec_idle_timeout_aborts_silent_hang_and_allows_active_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            hang_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, time
print(json.dumps({"type": "thread.started", "thread_id": "thr-hang-1"}), flush=True)
time.sleep(10)
""",
                name="fake_hang.py",
            )
            run_hang = tmp_path / "run_hang"
            code, out, _ = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    str(tmp_path),
                    "--codex-bin",
                    str(hang_bin),
                    "--prompt",
                    "hang",
                    "--idle-timeout",
                    "0.4",
                    "--no-preflight",
                    "--run-dir",
                    str(run_hang),
                ]
            )
            self.assertEqual(code, 1)
            self.assertIn("status: idle_timeout", out)
            self.assertIn("thread_id: thr-hang-1", out)
            meta = json.loads((run_hang / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["idle_timed_out"])
            self.assertEqual(meta["thread_id"], "thr-hang-1")
            self.assertIn("worker.idle_timeout", (run_hang / "events.jsonl").read_text(encoding="utf-8"))

            # Active stream emitting events every 0.15s for ~0.6s must NOT trip a 0.4s idle timeout
            active_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, sys, time
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
print(json.dumps({"type": "thread.started", "thread_id": "thr-active-1"}), flush=True)
for i in range(4):
    time.sleep(0.15)
    print(json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": f"step {i}"}}), flush=True)
print(json.dumps({"type": "turn.completed"}), flush=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write("finished smoothly")
""",
                name="fake_active.py",
            )
            run_ok = tmp_path / "run_active"
            code, out, _ = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    str(tmp_path),
                    "--codex-bin",
                    str(active_bin),
                    "--prompt",
                    "steady progress",
                    "--idle-timeout",
                    "0.45",
                    "--no-preflight",
                    "--run-dir",
                    str(run_ok),
                ]
            )
            self.assertEqual(code, 0)
            self.assertIn("status: ok", out)

    def test_managed_worktree_diff_summary_subdir_concurrent_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            head_sha = _init_git_repo(repo)
            wt_root = tmp_path / "wt_root"
            runs_root = tmp_path / "runs_root"

            fake_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, os, pathlib, sys
args = sys.argv[1:]
assert "--worktree" not in args, args
out_path = args[args.index("-o") + 1]
cwd = pathlib.Path(os.getcwd())
# Modify tracked file and create untracked file inside managed worktree
app = cwd / "app.py" if (cwd / "app.py").exists() else cwd / "src" / "app.py"
app.write_text(app.read_text(encoding="utf-8") + "d = 4\\n", encoding="utf-8")
(cwd / "new_note.txt").write_text("created\\n", encoding="utf-8")
print(json.dumps({"type": "thread.started", "thread_id": "wt-tid-1"}), flush=True)
print(json.dumps({"type": "turn.completed"}), flush=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write("Done in managed worktree")
""",
            )

            # 1. Start from repo/src subdirectory: effective_cwd must preserve subdir, main repo stays clean
            run_1 = runs_root / "20261221-120000-aaaa1111"
            code, out, _ = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    str(repo / "src"),
                    "--codex-bin",
                    str(fake_bin),
                    "--prompt",
                    "work in wt",
                    "--worktree",
                    "--worktrees-root",
                    str(wt_root),
                    "--no-preflight",
                    "--run-dir",
                    str(run_1),
                ]
            )
            self.assertEqual(code, 0)
            meta1 = json.loads((run_1 / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta1["worktree_managed"])
            self.assertFalse(meta1["worktree_cleaned"])
            self.assertEqual(meta1["base_head"], head_sha)
            self.assertEqual(meta1["worktree_head"], head_sha)
            self.assertTrue(meta1["effective_cwd"].endswith("/src"))
            self.assertIn("=== GIT DIFF SUMMARY ===", out)
            self.assertIn("dirty: True (tracked=1, untracked=1, head_changed=False)", out)
            self.assertTrue(meta1["diff_summary"]["dirty"])
            self.assertEqual(meta1["diff_summary"]["tracked_count"], 1)
            self.assertEqual(meta1["diff_summary"]["untracked_count"], 1)
            # Main repo working tree must remain untouched
            main_status = subprocess.run(
                ["git", "status", "--short"], cwd=repo, check=True, capture_output=True, text=True
            ).stdout.strip()
            self.assertEqual(main_status, "")

            # 2. Second concurrent-style run gets its own deterministic worktree path
            run_2 = runs_root / "20261221-120001-bbbb2222"
            code2, _, _ = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    str(repo),
                    "--codex-bin",
                    str(fake_bin),
                    "--prompt",
                    "second track",
                    "--worktree",
                    "--worktrees-root",
                    str(wt_root),
                    "--no-preflight",
                    "--run-dir",
                    str(run_2),
                ]
            )
            self.assertEqual(code2, 0)
            meta2 = json.loads((run_2 / "meta.json").read_text(encoding="utf-8"))
            self.assertNotEqual(meta1["worktree_path"], meta2["worktree_path"])

            # 3. Clean startup failure (network_error) auto-cleans its unused managed worktree
            net_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, time
for i in range(4):
    print(json.dumps({"type": "error", "message": "Reconnecting..."}), flush=True)
    time.sleep(0.03)
time.sleep(5)
""",
                name="fake_net_wt.py",
            )
            run_fail = runs_root / "20261221-120002-cccc3333"
            code_f, out_f, _ = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    str(repo),
                    "--codex-bin",
                    str(net_bin),
                    "--prompt",
                    "net fail",
                    "--worktree",
                    "--worktrees-root",
                    str(wt_root),
                    "--no-preflight",
                    "--run-dir",
                    str(run_fail),
                ]
            )
            self.assertEqual(code_f, 3)
            self.assertIn("cleaned: startup failure with no changes", out_f)
            meta_f = json.loads((run_fail / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta_f["worktree_cleaned"])
            self.assertFalse(Path(meta_f["worktree_path"]).exists())

            # 4. `worktrees` subcommand audits tracked worktrees accurately
            w_code, w_out, _ = _run_main_captured(["worktrees", "--runs-root", str(runs_root), "--json"])
            self.assertEqual(w_code, 0)
            wt_entries = json.loads(w_out)
            self.assertEqual(len(wt_entries), 3)
            by_name = {e["run_name"]: e for e in wt_entries}
            self.assertTrue(by_name[run_1.name]["dirty"])
            self.assertTrue(by_name[run_1.name]["exists"])
            self.assertFalse(by_name[run_fail.name]["exists"])

            wd_code, wd_out, _ = _run_main_captured(
                ["worktrees", "--runs-root", str(runs_root), "--dirty-only", "--json"]
            )
            self.assertEqual(wd_code, 0)
            self.assertEqual(len(json.loads(wd_out)), 2)

            # Cleanup test worktrees cleanly
            for m in (meta1, meta2):
                codex_run.remove_managed_worktree(repo, m["worktree_path"], force=True)

    def test_detect_created_worktree_disambiguates_concurrent_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cwd = tmp_path / "main"
            cwd.mkdir()
            wt_a = str((tmp_path / "wt_a").resolve())
            wt_b = str((tmp_path / "wt_b").resolve())
            pre = {str(cwd.resolve()): {"path": str(cwd.resolve()), "head": "aaa", "branch": "refs/heads/main"}}
            post = {
                **pre,
                wt_a: {"path": wt_a, "head": "aaa", "branch": ""},
                wt_b: {"path": wt_b, "head": "aaa", "branch": ""},
            }
            events = tmp_path / "events.jsonl"
            events.write_text(json.dumps({"cwd": wt_b}) + "\n", encoding="utf-8")
            wt, head, cands = codex_run.detect_created_worktree(pre, post, cwd, events, "")
            self.assertEqual(wt, wt_b)
            self.assertEqual(head, "aaa")
            self.assertEqual(set(cands), {wt_a, wt_b})


class AppServerIntegrationTests(unittest.TestCase):
    def _make_fake_app_server(self, tmp_path: Path, mode: str) -> Path:
        return _write_executable(
            tmp_path / f"fake_app_server_{mode}.py",
            f"""#!{sys.executable}
import json, os, sys

mode = {mode!r}
log_path = os.environ["RPC_LOG"]

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(msg) + "\\n")
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {{}}

    if method == "initialize":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"serverInfo": {{"name": "fake"}}}}}})
    elif method == "initialized":
        continue
    elif method == "thread/start":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"thread": {{"id": "app-thr-1"}}}}}})
        send({{"jsonrpc": "2.0", "method": "thread/started", "params": {{"thread": {{"id": "app-thr-1"}}}}}})
    elif method == "thread/fork":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"thread": {{"id": "app-fork-2"}}}}}})
        send({{"jsonrpc": "2.0", "method": "thread/started", "params": {{"thread": {{"id": "app-fork-2"}}}}}})
    elif method == "turn/start":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"turn": {{"id": "turn-1"}}}}}})
        send({{"jsonrpc": "2.0", "method": "turn/started", "params": {{"turn": {{"id": "turn-1"}}}}}})
        if mode == "oneshot":
            text = os.environ.get("FAKE_FINAL_TEXT", "app-server done")
            send({{"jsonrpc": "2.0", "method": "item/completed", "params": {{"item": {{"type": "agentMessage", "text": text}}}}}})
            send({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": "turn-1", "status": "completed"}}}}}})
    elif method == "turn/steer":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{"turnId": "turn-2"}}}})
    elif method == "turn/interrupt":
        send({{"jsonrpc": "2.0", "id": req_id, "result": {{}}}})
        send({{"jsonrpc": "2.0", "method": "turn/completed", "params": {{"turn": {{"id": "turn-2", "status": "interrupted"}}}}}})
""",
        )

    def test_app_server_fork_with_local_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img = tmp_path / "ui.png"
            img.write_bytes(b"fake-png")
            rpc_log = tmp_path / "rpc.jsonl"
            fake_bin = self._make_fake_app_server(tmp_path, "oneshot")
            run_dir = tmp_path / "run_app_fork"

            with mock.patch.dict(os.environ, {"RPC_LOG": str(rpc_log), "FAKE_FINAL_TEXT": "forked via app-server"}):
                code, out, _ = _run_main_captured(
                    [
                        "fork",
                        "--backend",
                        "app-server",
                        "--cwd",
                        str(tmp_path),
                        "--thread-id",
                        "orig-thr-0",
                        "--image",
                        str(img),
                        "--codex-bin",
                        str(fake_bin),
                        "--prompt",
                        "check ui",
                        "--no-preflight",
                        "--run-dir",
                        str(run_dir),
                    ]
                )
            self.assertEqual(code, 0)
            self.assertIn("source_thread_id: orig-thr-0", out)
            self.assertIn("thread_id: app-fork-2", out)

            rpc_msgs = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines()]
            methods = [m.get("method") for m in rpc_msgs]
            self.assertIn("thread/fork", methods)
            turn_start = next(m for m in rpc_msgs if m.get("method") == "turn/start")
            self.assertEqual(
                turn_start["params"]["input"],
                [
                    {"type": "text", "text": "check ui"},
                    {"type": "localImage", "path": str(img.resolve())},
                ],
            )

    def test_app_server_worktree_live_status_steer_with_image_and_interrupt(self) -> None:
        """Uses an isolated subprocess for the worker to avoid global redirect_stdout races,
        and simultaneously verifies --backend app-server + --worktree end-to-end."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            head_sha = _init_git_repo(repo)
            wt_root = tmp_path / "wt_root"
            img = tmp_path / "steer.png"
            img.write_bytes(b"steer-png")
            rpc_log = tmp_path / "rpc_live.jsonl"
            fake_bin = self._make_fake_app_server(tmp_path, "interactive")
            run_dir = tmp_path / "run_live"

            env = dict(os.environ)
            env["RPC_LOG"] = str(rpc_log)
            worker_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "start",
                    "--backend",
                    "app-server",
                    "--cwd",
                    str(repo),
                    "--worktree",
                    "--worktrees-root",
                    str(wt_root),
                    "--codex-bin",
                    str(fake_bin),
                    "--prompt",
                    "long refactor",
                    "--no-preflight",
                    "--run-dir",
                    str(run_dir),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )

            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    live = codex_run._read_json_safe(run_dir / "live.json")
                    if live and live.get("steerable") and live.get("turn_id"):
                        break
                    time.sleep(0.05)
                else:
                    self.fail("app-server worker did not become steerable in time")

                # 1. Live status includes managed worktree_path
                st_code, st_out, _ = _run_main_captured(["status", "--run-dir", str(run_dir), "--json"])
                self.assertEqual(st_code, 0)
                st_data = json.loads(st_out)
                self.assertTrue(st_data["running"])
                self.assertTrue(st_data["steerable"])
                self.assertEqual(st_data["turn_id"], "turn-1")
                self.assertTrue(st_data["worktree_path"])
                self.assertTrue(Path(st_data["worktree_path"]).is_dir())

                # 2. Steer with image
                sr_code, sr_out, _ = _run_main_captured(
                    [
                        "steer",
                        "--run-dir",
                        str(run_dir),
                        "--message",
                        "switch to layout B",
                        "--image",
                        str(img),
                    ]
                )
                self.assertEqual(sr_code, 0)
                self.assertIn("steers_sent: 1", sr_out)

                # 3. Interrupt
                ir_code, ir_out, _ = _run_main_captured(["interrupt", "--run-dir", str(run_dir)])
                self.assertEqual(ir_code, 0)
                self.assertIn("CODEX INTERRUPT REQUESTED", ir_out)

                w_out, _ = worker_proc.communicate(timeout=8.0)
                self.assertEqual(worker_proc.returncode, 5)
                self.assertIn("status: interrupted", w_out)

                meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
                self.assertTrue(meta["worktree_managed"])
                self.assertEqual(meta["base_head"], head_sha)
                wt_path = meta["worktree_path"]

                rpc_msgs = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines()]
                thread_start = next(m for m in rpc_msgs if m.get("method") == "thread/start")
                self.assertEqual(thread_start["params"]["cwd"], wt_path)
                steer_rpc = next(m for m in rpc_msgs if m.get("method") == "turn/steer")
                self.assertEqual(
                    steer_rpc["params"]["input"],
                    [
                        {"type": "text", "text": "switch to layout B"},
                        {"type": "localImage", "path": str(img.resolve())},
                    ],
                )
                codex_run.remove_managed_worktree(repo, wt_path, force=True)
            finally:
                if worker_proc.poll() is None:
                    worker_proc.kill()
                    worker_proc.wait()

    def test_app_server_idle_timeout_reports_idle_timeout_not_interrupted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rpc_log = tmp_path / "rpc_idle.jsonl"
            fake_bin = self._make_fake_app_server(tmp_path, "interactive")
            run_dir = tmp_path / "run_app_idle"

            with mock.patch.dict(os.environ, {"RPC_LOG": str(rpc_log)}):
                code, out, _ = _run_main_captured(
                    [
                        "start",
                        "--backend",
                        "app-server",
                        "--cwd",
                        str(tmp_path),
                        "--codex-bin",
                        str(fake_bin),
                        "--prompt",
                        "hang silently",
                        "--idle-timeout",
                        "0.4",
                        "--no-preflight",
                        "--run-dir",
                        str(run_dir),
                    ]
                )
            self.assertEqual(code, 1)
            self.assertIn("status: idle_timeout", out)
            meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertTrue(meta["idle_timed_out"])
            self.assertEqual(meta["thread_id"], "app-thr-1")
            rpc_msgs = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines()]
            self.assertIn("turn/interrupt", [m.get("method") for m in rpc_msgs])


class RunsAndPruneTests(unittest.TestCase):
    def _create_run_dir(
        self,
        root: Path,
        name: str,
        *,
        age_days: float,
        active: bool = False,
        status: str = "ok",
        usage: dict[str, Any] | None = None,
    ) -> Path:
        d = root / name
        d.mkdir(parents=True)
        started = time.time() - (age_days * 86400.0)
        (d / "live.json").write_text(
            json.dumps(
                {
                    "wrapper_pid": os.getpid() if active else 999999,
                    "action": "start",
                    "backend": "exec",
                    "steerable": False,
                    "mode": "workspace-write",
                    "cwd": "/tmp/demo",
                    "thread_id": f"tid-{name}",
                    "started_at": started,
                }
            ),
            encoding="utf-8",
        )
        if not active:
            (d / "meta.json").write_text(
                json.dumps(
                    {
                        "action": "start",
                        "backend": "exec",
                        "status": status,
                        "exit_code": 0 if status == "ok" else 1,
                        "cwd": "/tmp/demo",
                        "thread_id": f"tid-{name}",
                        "elapsed_seconds": 12.3,
                        "usage": usage,
                    }
                ),
                encoding="utf-8",
            )
        (d / "events.jsonl").write_text('{"type":"turn.completed"}\n' * 10, encoding="utf-8")
        return d

    def test_runs_and_prune_respects_active_keep_days_and_non_run_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active_dir = self._create_run_dir(root, "20261207-100000-aaaa1111", age_days=0.01, active=True)
            recent_dir = self._create_run_dir(
                root,
                "20261206-100000-bbbb2222",
                age_days=1.0,
                usage={"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 300},
            )
            old_dir_1 = self._create_run_dir(
                root,
                "20261101-100000-cccc3333",
                age_days=30.0,
                usage={"total": {"inputTokens": 500, "cachedInputTokens": 200, "outputTokens": 100}},
            )
            old_dir_2 = self._create_run_dir(root, "20261001-100000-dddd4444", age_days=60.0)
            unrelated_dir = root / "notes"
            unrelated_dir.mkdir()
            (unrelated_dir / "keep.txt").write_text("do not delete", encoding="utf-8")

            # runs text shows normalized token usage
            code, out_txt, _ = _run_main_captured(["runs", "--runs-root", str(root)])
            self.assertEqual(code, 0)
            self.assertIn("in=1200/cached=800/out=300", out_txt)
            self.assertIn("in=500/cached=200/out=100", out_txt)

            # runs --json
            code, out, _ = _run_main_captured(["runs", "--runs-root", str(root), "--json"])
            self.assertEqual(code, 0)
            items = json.loads(out)
            self.assertEqual([i["name"] for i in items], [active_dir.name, recent_dir.name, old_dir_1.name, old_dir_2.name])
            self.assertEqual(items[1]["usage_totals"], {"input": 1200, "cached": 800, "output": 300})

            # runs --active --json
            code, out, _ = _run_main_captured(["runs", "--runs-root", str(root), "--active", "--json"])
            self.assertEqual(code, 0)
            active_items = json.loads(out)
            self.assertEqual([i["name"] for i in active_items], [active_dir.name])

            # prune --dry-run keeps everything
            code, out, _ = _run_main_captured(
                ["prune", "--runs-root", str(root), "--days", "14", "--keep", "2", "--dry-run"]
            )
            self.assertEqual(code, 0)
            self.assertIn("would_remove: 2 run(s)", out)
            self.assertTrue(old_dir_1.exists() and old_dir_2.exists())

            # actual prune removes only the 2 old finished runs
            code, out, _ = _run_main_captured(
                ["prune", "--runs-root", str(root), "--days", "14", "--keep", "2"]
            )
            self.assertEqual(code, 0)
            self.assertIn("removed: 2 run(s)", out)
            self.assertTrue(active_dir.exists())
            self.assertTrue(recent_dir.exists())
            self.assertFalse(old_dir_1.exists())
            self.assertFalse(old_dir_2.exists())
            self.assertTrue((unrelated_dir / "keep.txt").exists())


if __name__ == "__main__":
    unittest.main()
