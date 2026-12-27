"""Async JSON-RPC 2.0 stdio client for `codex app-server --stdio` running in isolated CODEX_HOME."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable

NotificationHandler = Callable[[str, dict[str, Any]], Awaitable[None] | None]
ServerRequestHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class CodexRpcError(RuntimeError):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"Codex RPC error {code}: {message}")
        self.code = code
        self.rpc_message = message
        self.data = data


class CodexAppServerClient:
    def __init__(
        self,
        command: list[str],
        cwd: Path,
        *,
        env: dict[str, str] | None = None,
        on_notification: NotificationHandler | None = None,
        on_server_request: ServerRequestHandler | None = None,
    ) -> None:
        self.command = command
        self.cwd = cwd
        self.env = env
        self.on_notification = on_notification
        self.on_server_request = on_server_request

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._req_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self.stderr_tail: deque[str] = deque(maxlen=40)
        self.server_info: dict[str, Any] = {}

    async def start(self) -> dict[str, Any]:
        if self._proc is not None and self._proc.returncode is None:
            return self.server_info
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self._proc = await asyncio.create_subprocess_exec(
            *self.command,
            cwd=str(self.cwd),
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=32 * 1024 * 1024,
            creationflags=creationflags,
        )
        self._stdout_task = asyncio.create_task(self._read_stdout())
        self._stderr_task = asyncio.create_task(self._read_stderr())
        self.server_info = await self.request(
            "initialize",
            {"clientInfo": {"name": "seam", "version": "0.1.0"}, "capabilities": {}},
            timeout=20.0,
        )
        return self.server_info

    async def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 30.0) -> Any:
        if self._proc is None or self._proc.returncode is not None:
            raise RuntimeError("Codex app-server is not running.")
        self._req_id += 1
        rid = self._req_id
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(rid, None)

    async def _send(self, obj: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(raw)
            await self._proc.stdin.drain()

    async def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            while True:
                line = await self._proc.stdout.readline()
                if not line:
                    break
                s = line.decode("utf-8", errors="replace").strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" not in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            fut.set_exception(
                                CodexRpcError(
                                    int(err.get("code") or -1),
                                    str(err.get("message") or err),
                                    err.get("data"),
                                )
                            )
                        else:
                            fut.set_result(msg.get("result"))
                elif "id" in msg and "method" in msg:
                    asyncio.create_task(self._handle_server_request(msg["id"], str(msg["method"]), msg.get("params") or {}))
                elif "method" in msg and self.on_notification:
                    res = self.on_notification(str(msg["method"]), msg.get("params") or {})
                    if asyncio.iscoroutine(res):
                        asyncio.create_task(res)
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError("Codex app-server disconnected."))
            self._pending.clear()

    async def _handle_server_request(self, rpc_id: Any, method: str, params: dict[str, Any]) -> None:
        try:
            if self.on_server_request:
                result = await self.on_server_request(method, params)
            else:
                result = {"decision": "accept"}
            await self._send({"jsonrpc": "2.0", "id": rpc_id, "result": result})
        except Exception as exc:
            await self._send({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32000, "message": str(exc)}})

    async def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        while True:
            line = await self._proc.stderr.readline()
            if not line:
                break
            txt = line.decode("utf-8", errors="replace").rstrip()
            if txt:
                self.stderr_tail.append(txt)

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        for t in (self._stdout_task, self._stderr_task):
            if t and not t.done():
                t.cancel()
        self._proc = None
