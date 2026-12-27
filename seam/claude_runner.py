"""Async bidirectional headless runner for Claude Code (`claude -p --input-format stream-json --output-format stream-json`).

Runs inside isolated `CLAUDE_CONFIG_DIR` (`~/.seam/claude_home`) pointing strictly to seam's
local loopback DLP proxy so MCP/ACP/headless subagents can drive Claude Code with live streaming,
mid-turn interjection, exact token/call accounting, and automatic Part rollover.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .metrics import compute_anthropic_context_tokens

ClaudeEventCallback = Callable[[dict[str, Any]], None]


@dataclass
class ClaudeTurnResult:
    session_id: str = ""
    status: str = "completed"
    final_text: str = ""
    error: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    api_calls: int = 0
    last_input_tokens: int = 0
    last_cached_tokens: int = 0


class ClaudeStreamRunner:
    """Drives a persistent Claude Code `--input-format stream-json --output-format stream-json` process."""

    def __init__(
        self,
        command: list[str],
        cwd: Path,
        *,
        env: dict[str, str] | None = None,
        on_event: ClaudeEventCallback | None = None,
    ) -> None:
        self.command = command
        self.cwd = cwd
        self.env = env
        self.on_event = on_event

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._turn_done: asyncio.Event | None = None
        self._active_result: ClaudeTurnResult | None = None
        self.session_id: str = ""
        self.stderr_tail: deque[str] = deque(maxlen=40)

    async def start(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            return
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

    async def _write_json(self, obj: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            self._proc.stdin.write(raw)
            await self._proc.stdin.drain()

    async def send_turn(self, prompt: str) -> ClaudeTurnResult:
        await self.start()
        res = ClaudeTurnResult(session_id=self.session_id)
        done = asyncio.Event()
        self._active_result = res
        self._turn_done = done
        await self._write_json(
            {
                "type": "user",
                "message": {"role": "user", "content": prompt},
            }
        )
        await done.wait()
        self._active_result = None
        self._turn_done = None
        return res

    async def steer(self, text: str) -> bool:
        """Send a live mid-turn user message on stdin while Claude Code is executing."""
        if self._proc is None or self._proc.returncode is not None:
            return False
        await self._write_json(
            {
                "type": "user",
                "message": {"role": "user", "content": text},
            }
        )
        return True

    async def interrupt(self) -> None:
        """Interrupt active Claude Code turn cleanly."""
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except Exception:
                pass
        if self._active_result is not None:
            self._active_result.status = "interrupted"
        if self._turn_done is not None:
            self._turn_done.set()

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
                    evt = json.loads(s)
                except Exception:
                    continue
                if not isinstance(evt, dict):
                    continue
                self._handle_event(evt)
        finally:
            if self._active_result is not None and self._turn_done is not None and not self._turn_done.is_set():
                if not self._active_result.status or self._active_result.status == "running":
                    self._active_result.status = "failed"
                self._turn_done.set()

    def _handle_event(self, evt: dict[str, Any]) -> None:
        etype = str(evt.get("type") or "")
        if evt.get("session_id"):
            self.session_id = str(evt["session_id"])
            if self._active_result is not None:
                self._active_result.session_id = self.session_id

        res = self._active_result
        if res is not None:
            if etype == "assistant":
                msg = evt.get("message") if isinstance(evt.get("message"), dict) else {}
                usage = msg.get("usage")
                if isinstance(usage, dict):
                    eff_in, cached, _out = compute_anthropic_context_tokens(usage)
                    res.api_calls += 1
                    res.last_input_tokens = eff_in
                    res.last_cached_tokens = cached
                content = msg.get("content")
                if isinstance(content, list):
                    texts: list[str] = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "text" and block.get("text"):
                            texts.append(str(block["text"]))
                        elif btype == "tool_use":
                            res.tool_calls.append(
                                {"name": block.get("name"), "input": block.get("input")}
                            )
                    if texts:
                        res.final_text = "\n".join(texts)
            elif etype == "result":
                if evt.get("is_error"):
                    res.status = "failed"
                    res.error = str(evt.get("result") or evt.get("error") or "Claude turn failed")
                else:
                    res.status = "completed"
                    if evt.get("result") and not res.final_text:
                        res.final_text = str(evt["result"])
                usage = evt.get("usage")
                if isinstance(usage, dict):
                    eff_in, cached, _out = compute_anthropic_context_tokens(usage)
                    if eff_in > 0:
                        res.last_input_tokens = eff_in
                        res.last_cached_tokens = cached
                if self._turn_done is not None:
                    self._turn_done.set()

        if self.on_event:
            try:
                self.on_event(evt)
            except Exception:
                pass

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
