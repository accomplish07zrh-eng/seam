"""One OpenCode JSON stream per headless turn, with a persistent native session."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Callable

from .handoff import NativeJsonlSummary, opencode_summary


class OpenCodeRunner:
    def __init__(self, executable: str, model: str, cwd: Path, root: Path, env: dict[str, str],
                 on_event: Callable[[dict], None], session_id: str = "") -> None:
        self.command = [executable, "run", "--format", "json", "--pure", "--model", f"google/{model}"]
        self.cwd, self.root, self.env = cwd, root, env
        self.session_id = session_id
        self.on_event = on_event
        self.proc: asyncio.subprocess.Process | None = None
        self.summary: NativeJsonlSummary | None = None
        if session_id and not self.sync():
            raise ValueError("找不到匹配的 OpenCode 会话，请核对工作目录和原生记录")

    def sync(self) -> NativeJsonlSummary | None:
        self.summary = opencode_summary(self.root, self.cwd, self.session_id)
        if self.summary and self.summary.session_id:
            self.session_id = self.summary.session_id
        return self.summary

    async def send_turn(self, prompt: str) -> tuple[str, str, str | None]:
        cmd = self.command.copy()
        if self.session_id:
            cmd.extend(["--session", self.session_id])
        previous = self.summary.total_user_turns if self.summary else 0
        self.proc = proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=32 * 1024 * 1024,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        error = None
        try:
            # stdin preserves multiline input and avoids Windows argument length limits.
            assert proc.stdin and proc.stdout
            proc.stdin.write(prompt.encode())
            proc.stdin.close()
            async for line in proc.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "error":
                    info = event.get("error")
                    error = info.get("name", "OpenCode 请求失败") if isinstance(info, dict) else "OpenCode 请求失败"
                self.on_event(event)
            await proc.wait()
        finally:
            await self.close()
            self.proc = None
        summary = self.sync()
        if error:
            return "failed", "", error
        if not summary or summary.total_user_turns <= previous:
            return "failed", "", f"OpenCode 未记录新回合（退出码 {proc.returncode}）"
        if summary.interrupted or proc.returncode:
            return "interrupted", "", "OpenCode 回合中断"
        return "completed", summary.last_assistant_text, None

    async def close(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
