"""Async headless streaming runner for Gemini CLI (`gemini -p <prompt> -o stream-json --yolo --skip-trust`).

Runs strictly inside isolated `GEMINI_CLI_HOME` (`~/.seam/gemini_home`) pointing to seam's local loopback
DLP proxy so MCP/ACP/headless subagents can drive Gemini CLI with exact token accounting, resume continuity
across turns within a Part, and seamless Part rollover.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .metrics import compute_gemini_context_tokens

GeminiEventCallback = Callable[[dict[str, Any]], None]


@dataclass
class GeminiTurnResult:
    session_id: str = ""
    status: str = "completed"
    final_text: str = ""
    error: str | None = None
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    api_calls: int = 0
    last_input_tokens: int = 0
    last_cached_tokens: int = 0


class GeminiStreamRunner:
    """Drives Gemini CLI in `-p ... -o stream-json` mode, reusing `--session-id` / `--resume` within a Part."""

    def __init__(
        self,
        base_command: list[str],
        cwd: Path,
        *,
        env: dict[str, str] | None = None,
        session_id: str | None = None,
        on_event: GeminiEventCallback | None = None,
    ) -> None:
        self.base_command = list(base_command)
        self.cwd = cwd
        self.env = env
        self.session_id: str = session_id or str(uuid.uuid4())
        self._has_started_session: bool = bool(session_id)
        self.on_event = on_event

        self._proc: asyncio.subprocess.Process | None = None
        self.stderr_tail: deque[str] = deque(maxlen=40)

    async def start(self) -> None:
        return None

    async def send_turn(self, prompt: str) -> GeminiTurnResult:
        cmd = list(self.base_command)
        if self._has_started_session:
            cmd.extend(["--resume", self.session_id])
        else:
            cmd.extend(["--session-id", self.session_id])
        cmd.extend(["-p", prompt, "-o", "stream-json"])

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(self.cwd),
            env=self.env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=32 * 1024 * 1024,
            creationflags=creationflags,
        )
        self._proc = proc
        res = GeminiTurnResult(session_id=self.session_id)
        chunks: list[str] = []

        async def _drain_stderr() -> None:
            assert proc.stderr is not None
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                txt = line.decode("utf-8", errors="replace").rstrip()
                if txt:
                    self.stderr_tail.append(txt)

        stderr_task = asyncio.create_task(_drain_stderr())
        try:
            assert proc.stdout is not None
            while True:
                line = await proc.stdout.readline()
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
                self._process_event(evt, res, chunks)
        finally:
            await proc.wait()
            await stderr_task
            self._proc = None

        self._has_started_session = True
        if not res.final_text and chunks:
            res.final_text = "".join(chunks)
        if proc.returncode != 0 and res.status == "completed":
            res.status = "failed"
            if not res.error:
                res.error = "\n".join(list(self.stderr_tail)[-4:]) or f"Gemini CLI exited with code {proc.returncode}"
        return res

    def _process_event(
        self, evt: dict[str, Any], res: GeminiTurnResult, chunks: list[str]
    ) -> None:
        etype = str(evt.get("type") or "")
        if evt.get("session_id"):
            self.session_id = str(evt["session_id"])
            res.session_id = self.session_id

        if etype == "message":
            role = str(evt.get("role") or "")
            if role in ("assistant", "model", "gemini") and evt.get("content"):
                txt = str(evt["content"])
                chunks.append(txt)
                res.final_text = "".join(chunks)
        elif etype == "tool_use":
            res.tool_calls.append(
                {"name": evt.get("tool_name") or evt.get("name"), "input": evt.get("parameters") or evt.get("input")}
            )
        elif etype == "error":
            res.error = str(evt.get("message") or evt.get("error") or "Gemini CLI error")
        elif etype == "result":
            st = str(evt.get("status") or "success")
            if st != "success" or evt.get("error"):
                res.status = "failed"
                if evt.get("error"):
                    res.error = str(evt["error"])
            else:
                res.status = "completed"
            stats = evt.get("stats") if isinstance(evt.get("stats"), dict) else {}
            eff_in, cached, _out = compute_gemini_context_tokens(stats)
            if eff_in > 0 or stats.get("total_tokens"):
                res.api_calls += 1
                res.last_input_tokens = eff_in
                res.last_cached_tokens = cached

        if self.on_event:
            try:
                self.on_event(evt)
            except Exception:
                pass

    async def interrupt(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except Exception:
                pass

    async def close(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=3.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
        self._proc = None
