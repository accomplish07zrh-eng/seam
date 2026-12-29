"""Standard ACP (Agent Client Protocol) JSON-RPC 2.0 stdio adapter for `seam acp`.

Compatible with Zed, JetBrains, Neovim, and any ACP host: exposes seam's isolated dual-engine
(Codex + Claude Code) orchestrator with automatic multi-Part rollover and live streaming updates.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__, shared
from .config import EngineName, HandoffThresholds, SeamSessionConfig
from .isolation import default_seam_home
from .orchestrator import DualEngineOrchestrator, OrchestratorHooks


class SeamAcpServer:
    def __init__(
        self,
        *,
        seam_home: Path | None = None,
        default_engine: EngineName = "codex",
        codex_cmd: list[str] | None = None,
        claude_cmd: list[str] | None = None,
        gemini_cmd: list[str] | None = None,
    ) -> None:
        self.seam_home = (seam_home or default_seam_home()).resolve()
        self.default_engine: EngineName = default_engine
        self._codex_cmd = codex_cmd
        self._claude_cmd = claude_cmd
        self._gemini_cmd = gemini_cmd
        self.actor = "agent"
        self._sessions: dict[str, DualEngineOrchestrator] = {}
        self._write_lock = asyncio.Lock()

    async def _send(self, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False) + "\n"
        async with self._write_lock:
            sys.stdout.buffer.write(raw.encode("utf-8"))
            sys.stdout.flush()

    async def _notify_update(self, session_id: str, update: dict[str, Any]) -> None:
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": session_id, "update": update},
            }
        )

    async def run_stdio(self) -> None:
        loop = asyncio.get_running_loop()
        pending = set()
        try:
            while True:
                line = await loop.run_in_executor(None, sys.stdin.buffer.readline)
                if not line:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                except Exception:
                    continue
                if isinstance(msg, dict):
                    job = asyncio.create_task(self._handle_message(msg))
                    if msg.get("method") == "_seam/control":
                        pending.add(job)
                        job.add_done_callback(pending.discard)
            if pending:
                await asyncio.gather(*pending)
        finally:
            for orch in list(self._sessions.values()):
                await orch.close()
            self._sessions.clear()

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        method = str(msg.get("method") or "")
        rid = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        try:
            if method == "_seam/control":
                value = await shared.call(self.seam_home, "acp", params.get("actor",self.actor),
                                          params["operation"], params.get("params",{}))
                if rid is not None:
                    await self._send({"jsonrpc":"2.0","id":rid,"result":value})
                return
            if method == "initialize":
                self.actor = str((params.get("clientInfo") or {}).get("name") or "agent")[:40]
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "protocolVersion": int(params.get("protocolVersion") or 1),
                            "agentInfo": {"name": "seam", "title": "Seam Dual-Engine Agent", "version": __version__},
                            "agentCapabilities": {
                                "loadSession": True,
                                "promptCapabilities": {"embeddedContext": True, "image": False, "audio": False},
                            },
                            "authMethods": [],
                            "_meta": {"seamSharedControl":"_seam/control"},
                        },
                    }
                )
                return

            if method == "session/new":
                cwd = Path(str(params.get("cwd") or Path.cwd())).expanduser().resolve()
                meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
                eng_raw = str(meta.get("engine") or self.default_engine)
                engine: EngineName = eng_raw if eng_raw in ("codex", "claude", "gemini") else "codex"  # type: ignore[assignment]
                pinned_goal = str(meta.get("pinned_goal") or "")
                orch = await self._create_orch(cwd=cwd, engine=engine, pinned_goal=pinned_goal)
                await orch.start()
                sid = orch.store.session_id
                self._sessions[sid] = orch
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "sessionId": sid,
                            "modes": {
                                "currentModeId": "dlp_on" if orch.config.dlp_guard else "dlp_off",
                                "availableModes": [
                                    {"id": "dlp_on", "name": "DLP Shield ON", "description": "Live outbound secret/auth-header scrubbing enabled"},
                                    {"id": "dlp_off", "name": "DLP Shield OFF", "description": "Disable live outbound DLP scrubbing"},
                                    {"id": "goal_on", "name": "Goal Mode ON", "description": "Anchor multi-Part rollovers to pinned_goal"},
                                    {"id": "goal_off", "name": "Free-flow Mode", "description": "Roll over freely without pinned_goal"},
                                ],
                            },
                            "_meta": {"engine": engine},
                        },
                    }
                )
                return

            if method == "session/load":
                sid = str(params["sessionId"])
                cwd = Path(str(params.get("cwd") or Path.cwd())).expanduser().resolve()
                orch = self._sessions.get(sid)
                if orch is None:
                    orch = await self._create_orch(cwd=cwd, engine=self.default_engine)
                    await orch.start(resume=True, resume_session_id=sid)
                    self._sessions[orch.store.session_id] = orch
                await self._send({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": orch.store.session_id}})
                return

            if method == "session/prompt":
                sid = str(params["sessionId"])
                orch = self._sessions.get(sid)
                if orch is None:
                    raise KeyError(f"Unknown ACP sessionId: {sid}")
                blocks = params.get("prompt") or []
                prompt_parts: list[str] = []
                for b in blocks:
                    if isinstance(b, dict):
                        if b.get("type") == "text" and b.get("text"):
                            prompt_parts.append(str(b["text"]))
                        elif b.get("type") == "resource" and isinstance(b.get("resource"), dict):
                            txt = b["resource"].get("text")
                            if txt:
                                prompt_parts.append(str(txt))
                prompt_text = "\n".join(prompt_parts).strip()
                res = await orch.send_user_message(prompt_text)
                stop_reason = "cancelled" if res.get("status") == "interrupted" else "end_turn"
                await self._send(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {
                            "stopReason": stop_reason,
                            "_meta": {
                                "engine": orch.config.engine,
                                "part_index": res.get("part_index"),
                                "session_id": sid,
                            },
                        },
                    }
                )
                return

            if method == "session/cancel":
                sid = str(params.get("sessionId") or "")
                orch = self._sessions.get(sid)
                if orch is not None:
                    await orch.interrupt()
                if rid is not None:
                    await self._send({"jsonrpc": "2.0", "id": rid, "result": {}})
                return

            if method == "session/set_mode":
                sid = str(params.get("sessionId") or "")
                mode_id = str(params.get("modeId") or "")
                orch = self._sessions.get(sid)
                if orch is None:
                    raise KeyError(f"Unknown ACP sessionId: {sid}")
                if mode_id == "dlp_off":
                    orch.set_dlp_guard(False)
                elif mode_id == "dlp_on":
                    orch.set_dlp_guard(True)
                elif mode_id == "goal_on":
                    orch.set_goal(enabled=True)
                elif mode_id == "goal_off":
                    orch.set_goal(enabled=False)
                else:
                    if rid is not None:
                        await self._send(
                            {
                                "jsonrpc": "2.0",
                                "id": rid,
                                "error": {
                                    "code": -32602,
                                    "message": f"Unsupported modeId: {mode_id}. Supported: dlp_on, dlp_off, goal_on, goal_off",
                                },
                            }
                        )
                    return
                if rid is not None:
                    await self._send({"jsonrpc": "2.0", "id": rid, "result": {"currentModeId": mode_id}})
                return

            if rid is not None:
                await self._send(
                    {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Unknown ACP method: {method}"}}
                )
        except Exception as exc:
            if rid is not None:
                await self._send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": str(exc)}})

    async def _create_orch(
        self, *, cwd: Path, engine: EngineName, pinned_goal: str = ""
    ) -> DualEngineOrchestrator:
        holder: list[DualEngineOrchestrator] = []

        def _on_delta(txt: str) -> None:
            if holder:
                sid = holder[0].store.session_id
                asyncio.create_task(
                    self._notify_update(
                        sid,
                        {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": txt}},
                    )
                )

        def _on_tool(tool_name: str, status: str, payload: dict[str, Any]) -> None:
            if holder:
                sid = holder[0].store.session_id
                asyncio.create_task(
                    self._notify_update(
                        sid,
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": str(payload.get("id") or tool_name),
                            "title": tool_name,
                            "status": status,
                        },
                    )
                )

        def _on_rollover(old_p: int, new_p: int, reason: str) -> None:
            if holder:
                sid = holder[0].store.session_id
                asyncio.create_task(
                    self._notify_update(
                        sid,
                        {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {
                                "type": "text",
                                "text": f"[seam rollover Part {old_p} -> Part {new_p}: {reason}]",
                            },
                        },
                    )
                )

        cfg = SeamSessionConfig(
            cwd=cwd,
            engine=engine,
            seam_home=self.seam_home,
            thresholds=HandoffThresholds(),
            goal_enabled=bool(pinned_goal.strip()),
            pinned_goal=pinned_goal.strip(),
            codex_cmd=self._codex_cmd,
            claude_cmd=self._claude_cmd,
            gemini_cmd=self._gemini_cmd,
        )
        orch = DualEngineOrchestrator(
            cfg,
            hooks=OrchestratorHooks(
                on_text_delta=_on_delta,
                on_tool_event=_on_tool,
                on_rollover=_on_rollover,
            ),
        )
        holder.append(orch)
        return orch


def run_acp_server_cli(seam_home: Path | None = None, default_engine: EngineName = "codex") -> int:
    srv = SeamAcpServer(seam_home=seam_home, default_engine=default_engine)
    asyncio.run(srv.run_stdio())
    return 0
