"""Offline mock `codex app-server --stdio` for dual-engine E2E tests (zero API calls)."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from typing import Any


class MockCodexServer:
    def __init__(self) -> None:
        self._iid = uuid.uuid4().hex[:6]
        self._tseq = 0
        self._turn_seq = 0
        self._threads: dict[str, dict[str, Any]] = {}
        self._active: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def send(self, obj: dict[str, Any]) -> None:
        async with self._lock:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self.send({"method": method, "params": params})

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            raw = await loop.run_in_executor(None, sys.stdin.readline)
            if not raw:
                break
            raw = raw.strip()
            if not raw:
                continue
            msg = json.loads(raw)
            if "id" in msg and "method" in msg:
                asyncio.create_task(self._handle(msg["id"], msg["method"], msg.get("params") or {}))

    async def _handle(self, rid: Any, method: str, params: dict[str, Any]) -> None:
        if method == "initialize":
            await self.send({"id": rid, "result": {"userAgent": "mock-codex/0.180"}})
            return
        if method == "thread/start":
            self._tseq += 1
            tid = f"thr_{self._iid}_{self._tseq}"
            self._threads[tid] = {
                "id": tid,
                "dev_instr": params.get("developerInstructions"),
                "turns": [],
                "tot_in": 0,
                "tot_cached": 0,
                "tot_out": 0,
            }
            await self.send({"id": rid, "result": {"thread": {"id": tid}, "model": "gpt-6.3-astra"}})
            return
        if method == "thread/resume":
            tid = str(params["threadId"])
            self._threads.setdefault(tid, {"id": tid, "turns": [], "tot_in": 0, "tot_cached": 0, "tot_out": 0})
            await self.send({"id": rid, "result": {"thread": {"id": tid}, "model": "gpt-6.3-astra"}})
            return
        if method == "thread/read":
            tid = str(params["threadId"])
            t = self._threads.get(tid, {"turns": []})
            await self.send({"id": rid, "result": {"thread": {"id": tid, "turns": t["turns"]}}})
            return
        if method == "turn/start":
            tid = str(params["threadId"])
            self._turn_seq += 1
            turn_id = f"turn_{self._turn_seq}"
            prompt = "\n".join(str(x.get("text") or "") for x in (params.get("input") or []))
            st = {"tid": tid, "turn_id": turn_id, "prompt": prompt, "steers": [], "interrupted": False}
            self._active[turn_id] = st
            self._threads[tid]["turns"].append({"id": turn_id, "items": [{"type": "userMessage", "text": prompt}]})
            await self.send({"id": rid, "result": {"turn": {"id": turn_id}}})
            asyncio.create_task(self._exec(st))
            return
        if method == "turn/steer":
            st = self._active.get(str(params["expectedTurnId"]))
            if st is None:
                await self.send({"id": rid, "error": {"code": -32001, "message": "not active"}})
                return
            txt = "\n".join(str(x.get("text") or "") for x in (params.get("input") or []))
            st["steers"].append(txt)
            await self.send({"id": rid, "result": {"ok": True}})
            return
        if method == "turn/interrupt":
            st = self._active.get(str(params["turnId"]))
            if st is not None:
                st["interrupted"] = True
            await self.send({"id": rid, "result": {"ok": True}})
            return
        await self.send({"id": rid, "result": {}})

    async def _exec(self, st: dict[str, Any]) -> None:
        tid = st["tid"]
        turn_id = st["turn_id"]
        prompt = st["prompt"]
        tinfo = self._threads[tid]
        has_handoff = "<handoff_packet" in prompt
        m = re.findall(r"\[STEPS=(\d+)\]", prompt)
        steps = int(m[-1]) if m else 2
        if has_handoff:
            nm = re.search(r"\[NEXT_STEPS=(\d+)\]", prompt)
            if nm:
                steps = int(nm.group(1))
        trigger_dlp = "[DLP_400]" in prompt and not has_handoff
        steered_soft = False
        for step in range(1, steps + 1):
            await asyncio.sleep(0.015)
            if st["interrupted"]:
                await self.notify("turn/completed", {"threadId": tid, "turn": {"id": turn_id, "status": "interrupted"}})
                self._active.pop(turn_id, None)
                return
            tinfo["tot_in"] += 60_000
            tinfo["tot_cached"] += 55_000
            tinfo["tot_out"] += 200
            await self.notify(
                "thread/tokenUsage/updated",
                {
                    "threadId": tid,
                    "turnId": turn_id,
                    "tokenUsage": {
                        "last": {"inputTokens": 60_000, "cachedInputTokens": 55_000, "outputTokens": 200, "totalTokens": 60_200},
                        "total": {"inputTokens": tinfo["tot_in"], "cachedInputTokens": tinfo["tot_cached"], "outputTokens": tinfo["tot_out"], "totalTokens": tinfo["tot_in"] + tinfo["tot_out"]},
                    },
                },
            )
            if trigger_dlp and step >= 2:
                err = {"message": "当前请求包含接口认证头代码（如 Authorization: Bearer ...），平台不转发"}
                await self.notify("error", {"error": err})
                await self.notify("turn/completed", {"threadId": tid, "turn": {"id": turn_id, "status": "failed", "error": err}})
                self._active.pop(turn_id, None)
                return
            await asyncio.sleep(0.02)
            if any('mode="soft_stop"' in s for s in st["steers"]):
                steered_soft = True
                break

        if steered_soft:
            msg = (
                "<handoff_packet>\n"
                "  <goal>Codex task [NEXT_STEPS=2]</goal>\n"
                "  <anchors>src/main.py:1-50</anchors>\n"
                "  <modified_files>src/main.py</modified_files>\n"
                "  <verified>pytest ok</verified>\n"
                "  <ruled_out>no compact</ruled_out>\n"
                "  <next_actions>1. finish step B</next_actions>\n"
                "</handoff_packet>"
            )
        else:
            msg = f"CODEX_DONE(tid={tid}, has_handoff={has_handoff}, dev_guard={bool(tinfo.get('dev_instr'))}, steps={steps})"
        await self.notify("item/agentMessage/delta", {"threadId": tid, "turnId": turn_id, "delta": msg})
        await self.notify("item/completed", {"threadId": tid, "turnId": turn_id, "item": {"type": "agentMessage", "text": msg}})
        await self.notify("turn/completed", {"threadId": tid, "turn": {"id": turn_id, "status": "completed"}})
        self._active.pop(turn_id, None)


if __name__ == "__main__":
    # Match the native CLI wire format even on Windows with a legacy code page.
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(MockCodexServer().run())
