#!/usr/bin/env python3
"""Offline stdlib-only unit and integration tests for scripts/codex_run.py."""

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
import threading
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


class SchemaValidationTests(unittest.TestCase):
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

        # Missing confidence, bool for integer line, invalid enum, extra field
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


class CommandBuildAndPreflightTests(unittest.TestCase):
    def test_build_command_start_resume_fork_and_app_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img1 = tmp_path / "shot1.png"
            img2 = tmp_path / "shot2.png"
            img1.write_bytes(b"png1")
            img2.write_bytes(b"png2")
            report = tmp_path / "report.md"

            # start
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
                ]
            )
            images = codex_run.resolve_images(args.image)
            cfgs = codex_run.validate_config_overrides(args.config)
            cmd = codex_run.build_command(args, "/bin/codex", tmp_path, report, None, images=images, config_overrides=cfgs)
            self.assertEqual(cmd[:4], ["/bin/codex", "-p", "fast", "exec"])
            # Images must appear before --json so variadic -i never swallows positional '-'
            self.assertLess(cmd.index("-i"), cmd.index("--json"))
            self.assertEqual(cmd.count("-i"), 2)
            self.assertIn('web_search="live"', cmd)
            self.assertIn("--worktree", cmd)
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

    def test_validation_rejects_bad_config_or_missing_image(self) -> None:
        with self.assertRaises(ValueError):
            codex_run.validate_config_overrides(["no_equals_sign"])
        with self.assertRaises(ValueError):
            codex_run.validate_config_overrides(["=empty_key"])
        with self.assertRaises(FileNotFoundError):
            codex_run.resolve_images(["/nonexistent/path/image.png"])

    def test_resolve_preflight_targets_profile_and_config_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp)
            (codex_home / "config.toml").write_text(
                '\n'.join(
                    [
                        'model_provider = "base"',
                        '[model_providers.base]',
                        'base_url = "https://base.example/v1"',
                        '[model_providers.alt]',
                        'base_url = "https://alt.example/v1"',
                        '[profiles.classic]',
                        'model_provider = "alt"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            (codex_home / "v2prof.config.toml").write_text(
                '\n'.join(
                    [
                        'model_provider = "v2"',
                        '[model_providers.v2]',
                        'base_url = "https://v2.example/api"',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False):
                # Default from config.toml
                self.assertEqual(
                    codex_run.resolve_preflight_targets()[0],
                    "https://base.example/v1/models",
                )
                # Classic [profiles.<name>]
                self.assertEqual(
                    codex_run.resolve_preflight_targets(profile="classic")[0],
                    "https://alt.example/v1/models",
                )
                # V2 layered <profile>.config.toml
                self.assertEqual(
                    codex_run.resolve_preflight_targets(profile="v2prof")[0],
                    "https://v2.example/api/models",
                )
                # CLI -c override wins over profile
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
    def _make_fake_exec_codex(self, tmp_path: Path, script_body: str) -> Path:
        return _write_executable(
            tmp_path / "fake_codex.py",
            f"#!{sys.executable}\n" + script_body,
        )

    def test_exec_valid_and_invalid_receipt_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fake_bin = self._make_fake_exec_codex(
                tmp_path,
                """
import json, os, sys
args = sys.argv[1:]
out_path = args[args.index("-o") + 1]
payload = os.environ["FAKE_PAYLOAD"]
print(json.dumps({"type": "thread.started", "thread_id": "thr-receipt-1"}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}), flush=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write(payload)
""",
            )

            valid_task = json.dumps(
                {
                    "status": "completed",
                    "summary": "All done",
                    "cwd": str(tmp_path),
                    "base_head": None,
                    "changed_files": ["a.py"],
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
                        str(tmp_path),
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

            # Schema-invalid JSON must set receipt_valid=False and NOT save receipt.json
            run_bad = tmp_path / "run_bad"
            with mock.patch.dict(os.environ, {"FAKE_PAYLOAD": '{"status": "completed"}'}):
                code, out, _ = _run_main_captured(
                    [
                        "start",
                        "--cwd",
                        str(tmp_path),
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

            net_bin = _write_executable(
                tmp_path / "fake_net.py",
                f"""#!{sys.executable}
import json, time
for i in range(5):
    print(json.dumps({{"type": "error", "message": f"Reconnecting... attempt {{i+1}}"}}), flush=True)
    time.sleep(0.05)
time.sleep(5)
""",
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

    def test_exec_worktree_auto_capture_with_real_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            repo.mkdir()
            wt_dir = (tmp_path / "created-wt").resolve()

            subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True, capture_output=True)
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
            head_sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
            ).stdout.strip()

            fake_bin = self._make_fake_exec_codex(
                tmp_path,
                f"""
import json, subprocess, sys
args = sys.argv[1:]
assert "--worktree" in args
out_path = args[args.index("-o") + 1]
subprocess.run(["git", "worktree", "add", "--detach", {str(wt_dir)!r}, "HEAD"], check=True, capture_output=True)
print(json.dumps({{"type": "thread.started", "thread_id": "wt-tid-1"}}), flush=True)
print(json.dumps({{"type": "turn.completed"}}), flush=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write("Done without mentioning pwd")
""",
            )
            run_dir = tmp_path / "run_wt"
            code, out, _ = _run_main_captured(
                [
                    "start",
                    "--cwd",
                    str(repo),
                    "--codex-bin",
                    str(fake_bin),
                    "--prompt",
                    "work in wt",
                    "--worktree",
                    "--no-preflight",
                    "--run-dir",
                    str(run_dir),
                ]
            )
            self.assertEqual(code, 0)
            self.assertIn(f"worktree_path: {wt_dir}", out)
            self.assertIn(f"base_head: {head_sha}", out)
            meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["worktree_path"], str(wt_dir))
            self.assertEqual(meta["worktree_head"], head_sha)
            self.assertEqual(meta["base_head"], head_sha)

            # Cleanup git worktree cleanly
            subprocess.run(["git", "worktree", "remove", "--force", str(wt_dir)], cwd=repo, check=True, capture_output=True)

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

    def test_app_server_live_status_steer_with_image_and_interrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img = tmp_path / "steer.png"
            img.write_bytes(b"steer-png")
            rpc_log = tmp_path / "rpc_live.jsonl"
            fake_bin = self._make_fake_app_server(tmp_path, "interactive")
            run_dir = tmp_path / "run_live"
            result_box: dict[str, Any] = {}

            def _worker() -> None:
                with mock.patch.dict(os.environ, {"RPC_LOG": str(rpc_log)}):
                    result_box["res"] = _run_main_captured(
                        [
                            "start",
                            "--backend",
                            "app-server",
                            "--cwd",
                            str(tmp_path),
                            "--codex-bin",
                            str(fake_bin),
                            "--prompt",
                            "long refactor",
                            "--no-preflight",
                            "--run-dir",
                            str(run_dir),
                        ]
                    )

            t = threading.Thread(target=_worker, daemon=True)
            t.start()

            # Wait for live.json to expose turn_id and steerable control channel
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                live = codex_run._read_json_safe(run_dir / "live.json")
                if live and live.get("steerable") and live.get("turn_id"):
                    break
                time.sleep(0.05)
            else:
                self.fail("app-server worker did not become steerable in time")

            # 1. Live status
            st_code, st_out, _ = _run_main_captured(["status", "--run-dir", str(run_dir), "--json"])
            self.assertEqual(st_code, 0)
            st_data = json.loads(st_out)
            self.assertTrue(st_data["running"])
            self.assertTrue(st_data["steerable"])
            self.assertEqual(st_data["turn_id"], "turn-1")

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

            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
            w_code, w_out, _ = result_box["res"]
            self.assertEqual(w_code, 5)
            self.assertIn("status: interrupted", w_out)

            rpc_msgs = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines()]
            steer_rpc = next(m for m in rpc_msgs if m.get("method") == "turn/steer")
            self.assertEqual(
                steer_rpc["params"]["input"],
                [
                    {"type": "text", "text": "switch to layout B"},
                    {"type": "localImage", "path": str(img.resolve())},
                ],
            )


class RunsAndPruneTests(unittest.TestCase):
    def _create_run_dir(
        self,
        root: Path,
        name: str,
        *,
        age_days: float,
        active: bool = False,
        status: str = "ok",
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
            recent_dir = self._create_run_dir(root, "20261206-100000-bbbb2222", age_days=1.0)
            old_dir_1 = self._create_run_dir(root, "20261101-100000-cccc3333", age_days=30.0)
            old_dir_2 = self._create_run_dir(root, "20261001-100000-dddd4444", age_days=60.0)
            unrelated_dir = root / "notes"
            unrelated_dir.mkdir()
            (unrelated_dir / "keep.txt").write_text("do not delete", encoding="utf-8")

            # runs --json
            code, out, _ = _run_main_captured(["runs", "--runs-root", str(root), "--json"])
            self.assertEqual(code, 0)
            items = json.loads(out)
            self.assertEqual([i["name"] for i in items], [active_dir.name, recent_dir.name, old_dir_1.name, old_dir_2.name])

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
