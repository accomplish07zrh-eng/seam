"""Offline stdio E2E tests for `seam mcp-server` and `seam acp` external AI subagent adapters."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

MOCK_CODEX = Path(__file__).parent / "mock_codex_server.py"
MOCK_CLAUDE = Path(__file__).parent / "mock_claude_cli.py"


async def _rpc_call(proc: asyncio.subprocess.Process, req: dict) -> dict:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
    await proc.stdin.drain()
    while True:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
        assert line, "Server closed stdout unexpectedly"
        msg = json.loads(line.decode("utf-8"))
        if msg.get("id") == req["id"]:
            return msg


def test_e2e_mcp_server_dual_engine_subagent_lifecycle(tmp_path: Path):
    async def _run():
        runner = (
            "import asyncio, pathlib, sys; "
            "from seam.mcp_server import SeamMcpServer; "
            f"srv = SeamMcpServer(seam_home=pathlib.Path({str(tmp_path / '.seam')!r}), "
            f"codex_cmd=[sys.executable, '-u', {str(MOCK_CODEX)!r}], "
            f"claude_cmd=[sys.executable, '-u', {str(MOCK_CLAUDE)!r}]); "
            "asyncio.run(srv.run_stdio())"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-c",
            runner,
            cwd=str(Path(__file__).parent.parent),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            init = await _rpc_call(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init["result"]["serverInfo"]["name"] == "seam"

            tools = await _rpc_call(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            names = {t["name"] for t in tools["result"]["tools"]}
            assert {"seam_start_session", "seam_run_turn", "seam_poll_turn", "seam_steer_turn", "seam_list_sessions"} <= names

            # Start isolated Claude Code subagent session via MCP!
            s_resp = await _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "seam_start_session",
                        "arguments": {"engine": "claude", "cwd": str(tmp_path), "title": "MCP Claude 任务"},
                    },
                },
            )
            s_data = json.loads(s_resp["result"]["content"][0]["text"])
            sid = s_data["session_id"]
            assert s_data["engine"] == "claude"

            # Run a turn synchronously
            r_resp = await _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "seam_run_turn",
                        "arguments": {"session_id": sid, "prompt": "检查架构 [STEPS=2]", "wait": True},
                    },
                },
            )
            r_data = json.loads(r_resp["result"]["content"][0]["text"])
            assert r_data["status"] == "completed"
            assert "CLAUDE_DONE" in r_data["result"]["final_text"]

            # Close cleanly
            c_resp = await _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "seam_close_session", "arguments": {"session_id": sid}},
                },
            )
            assert json.loads(c_resp["result"]["content"][0]["text"])["closed"] is True
        finally:
            if proc.stdin:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    asyncio.run(_run())


def test_e2e_acp_server_streaming_updates_and_dual_engine(tmp_path: Path):
    async def _run():
        runner = (
            "import asyncio, pathlib, sys; "
            "from seam.acp_server import SeamAcpServer; "
            f"srv = SeamAcpServer(seam_home=pathlib.Path({str(tmp_path / '.seam')!r}), "
            f"codex_cmd=[sys.executable, '-u', {str(MOCK_CODEX)!r}], "
            f"claude_cmd=[sys.executable, '-u', {str(MOCK_CLAUDE)!r}]); "
            "asyncio.run(srv.run_stdio())"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-c",
            runner,
            cwd=str(Path(__file__).parent.parent),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            init = await _rpc_call(
                proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}
            )
            assert init["result"]["agentInfo"]["name"] == "seam"
            assert init["result"]["agentCapabilities"]["loadSession"] is True

            new_s = await _rpc_call(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": str(tmp_path), "_meta": {"engine": "codex"}},
                },
            )
            sid = new_s["result"]["sessionId"]

            # Send ACP prompt and verify streamed `session/update` notifications + `end_turn` result
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(
                (
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "session/prompt",
                            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "执行单测 [STEPS=2]"}]},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
            )
            await proc.stdin.drain()

            updates: list[dict] = []
            final_resp: dict | None = None
            while final_resp is None:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
                msg = json.loads(line.decode("utf-8"))
                if msg.get("method") == "session/update":
                    updates.append(msg["params"]["update"])
                elif msg.get("id") == 3:
                    final_resp = msg

            assert final_resp["result"]["stopReason"] == "end_turn"
            assert any(u.get("sessionUpdate") == "agent_message_chunk" for u in updates)
        finally:
            if proc.stdin:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    asyncio.run(_run())
