"""`codex app-server --stdio` JSON-RPC v2 backend with local atomic control channel and idle-timeout guard."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .common import (
    _one_line,
    _read_json_safe,
    _terminate_process_group,
    _write_json_atomic,
    tail_text,
)
from .events import (
    extract_last_message_from_events,
    extract_thread_id,
    launch_watch_terminal,
)


class RpcError(RuntimeError):
    """Raised when a JSON-RPC call to `codex app-server` returns an error."""

    def __init__(self, message: str, code: int | None = None, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


def send_control_command(control_dir: Path, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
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


def run_app_server_backend(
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
    images: list[Path] | None = None,
    *,
    live_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    del job_id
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
        "source_thread_id": args.thread_id if args.action == "fork" else None,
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
        "idle_timed_out": False,
        "active_writer_locked": False,
        "status": "error",
        "report_text": "",
        "last_agent_message": "",
        "delta_buffers": {},
        "changed_files": [],
        "recent_items": [],
        "control_dir": str(control_dir),
        "last_activity_mono": start_mono,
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
            payload: dict[str, Any] = {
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
        if live_extra:
            payload.update(live_extra)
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
                raise RpcError(f"Failed sending {method}: {exc}") from exc
            if not ev.wait(timeout=timeout):
                with rpc_lock:
                    pending_rpcs.pop(req_id, None)
                raise RpcError(f"Timed out waiting for app-server RPC response: {method}")
            if "error" in box:
                err = box["error"]
                if isinstance(err, dict):
                    raise RpcError(str(err.get("message") or err), err.get("code"), err.get("data"))
                raise RpcError(str(err))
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
                    with state_lock:
                        state["last_activity_mono"] = time.monotonic()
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
                            "worktree_path": (live_extra or {}).get("worktree_path"),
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
                    steer_images = [
                        str(p) for p in (req.get("images") or []) if isinstance(p, str) and p.strip()
                    ]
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
                            steer_input: list[dict[str, Any]] = [{"type": "text", "text": message}]
                            for img_path in steer_images:
                                steer_input.append({"type": "localImage", "path": img_path})
                            sres = rpc_call(
                                "turn/steer",
                                {
                                    "threadId": tid,
                                    "expectedTurnId": turn_id,
                                    "input": steer_input,
                                },
                                timeout=15.0,
                            )
                            with state_lock:
                                state["steers_sent"] += 1
                                state["last_activity_mono"] = time.monotonic()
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
                        except RpcError as exc:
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
                        except RpcError as exc:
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
                        "version": "2.1.0",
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

            # 3. Start, resume, or fork thread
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
                    raise RpcError(f"thread/start did not return thread.id: {t_resp}")
                with state_lock:
                    state["thread_id"] = tid
            elif args.action == "fork":
                thread_params = {
                    "threadId": args.thread_id,
                    "cwd": str(cwd),
                    "approvalPolicy": "never",
                    "sandbox": sandbox_mode,
                }
                if args.model:
                    thread_params["model"] = args.model
                if args.ephemeral:
                    thread_params["ephemeral"] = True
                t_resp = rpc_call("thread/fork", thread_params, timeout=30.0)
                tid = extract_thread_id(t_resp)
                if not tid:
                    raise RpcError(f"thread/fork did not return thread.id: {t_resp}")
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
            turn_input: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
            for img in images or []:
                turn_input.append({"type": "localImage", "path": str(img)})
            turn_params: dict[str, Any] = {
                "threadId": tid,
                "cwd": str(cwd),
                "approvalPolicy": "never",
                "input": turn_input,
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
                state["last_activity_mono"] = time.monotonic()
            write_live(proc.pid)

            # 5. Wait for turn completion (with optional idle-timeout silence guard)
            timeout = float(args.timeout) if args.timeout and args.timeout > 0 else None
            idle_timeout = float(getattr(args, "idle_timeout", 0.0) or 0.0)

            def _graceful_interrupt() -> None:
                with state_lock:
                    active_tid = state["thread_id"]
                    active_turn = state["turn_id"]
                if active_tid and active_turn:
                    try:
                        rpc_call("turn/interrupt", {"threadId": active_tid, "turnId": active_turn}, timeout=5.0)
                        turn_done_event.wait(timeout=5.0)
                    except RpcError:
                        pass

            if idle_timeout <= 0:
                if not turn_done_event.wait(timeout=timeout):
                    with state_lock:
                        state["timed_out"] = True
                    _graceful_interrupt()
            else:
                last_stderr_size = 0
                while not turn_done_event.is_set():
                    now = time.monotonic()
                    try:
                        stderr_size = stderr_path.stat().st_size
                    except OSError:
                        stderr_size = last_stderr_size
                    if stderr_size > last_stderr_size:
                        last_stderr_size = stderr_size
                        with state_lock:
                            state["last_activity_mono"] = now

                    remaining_wall: float | None = None
                    if timeout is not None:
                        remaining_wall = timeout - (now - start_mono)
                        if remaining_wall <= 0:
                            with state_lock:
                                state["timed_out"] = True
                            _graceful_interrupt()
                            break

                    with state_lock:
                        last_act = float(state["last_activity_mono"])
                        active_tid = state["thread_id"]
                    remaining_idle = idle_timeout - (now - last_act)
                    if remaining_idle <= 0:
                        with state_lock:
                            state["idle_timed_out"] = True
                            state["timed_out"] = True
                        append_synthetic_event(
                            {
                                "type": "worker.idle_timeout",
                                "idle_timeout_seconds": idle_timeout,
                                "thread_id": active_tid,
                            }
                        )
                        _graceful_interrupt()
                        break

                    slice_sec = min(0.2, remaining_idle)
                    if remaining_wall is not None:
                        slice_sec = min(slice_sec, remaining_wall)
                    turn_done_event.wait(timeout=max(0.02, slice_sec))
        except RpcError as exc:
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
        elif state["idle_timed_out"]:
            state["status"] = "idle_timeout"
            state["exit_code"] = 1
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
