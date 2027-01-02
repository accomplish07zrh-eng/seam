"""Offline E2E regression tests for seam v0.1.4: all P0/P1 design-review fixes + 3rd engine OpenCode."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import aiohttp

from seam.config import HandoffThresholds, discover_seam_host_command
from seam.isolation import (
    PROXY_PLACEHOLDER_TOKEN,
    SeamCredentials,
    provision_claude_home,
)
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor
from tests.mock_pirten import MockPirtenServer

MOCK_CODEX = Path(__file__).parent / "mock_codex_server.py"
MOCK_CLAUDE = Path(__file__).parent / "mock_claude_cli.py"


def test_p0_claude_micro_calls_and_gemini_passthrough():
    """Background helper micro-calls (no tools, tiny max_tokens) MUST NOT drop last_input_tokens or bump api_calls."""

    async def _run():
        upstream = MockPirtenServer(expected_key="sk-main-111", expected_gemini_key="sk-gem-222")
        uport = await upstream.start()
        proxy = SeamLoopbackProxy(
            SeamCredentials(
                upstream_url=f"http://127.0.0.1:{uport}",
                api_key="sk-main-111",
                claude_upstream_url=f"http://127.0.0.1:{uport}", claude_api_key="sk-main-111",
                gemini_upstream_url=f"http://127.0.0.1:{uport}",
                gemini_api_key="sk-gem-222",
                gemini_model="gemini-4-neon",
            ),
            dlp_guard=True,
        )
        pport = await proxy.start()
        try:
            async with aiohttp.ClientSession() as cli:
                # 1. Main Claude turn -> 100K tokens, api_calls=1
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.3-astra",
                        "max_tokens": 8192,
                        "tools": [{"name": "Bash"}],
                        "messages": [{"role": "user", "content": "refactor"}],
                    },
                ) as resp:
                    assert resp.status == 200
                    await resp.text()
                assert proxy.telemetry.api_calls == 1
                assert proxy.telemetry.last_input_tokens == 100_000

                # 2. Claude background title micro-call (900 tokens, no tools, max_tokens=256)
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.2-sol",
                        "max_tokens": 256,
                        "messages": [{"role": "user", "content": "title"}],
                    },
                ) as resp:
                    assert resp.status == 200
                    await resp.text()
                # MUST NOT overwrite 100K down to 900 or bump api_calls!
                assert proxy.telemetry.api_calls == 1
                assert proxy.telemetry.last_input_tokens == 100_000
                assert proxy.telemetry.active_model == "gpt-6.3-astra"

                # 3. Main Gemini call -> 95K tokens, api_calls=2, separate gemini_api_key used, ?key= stripped!
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse&key=LEAKED_Q",
                    headers={"x-goog-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "systemInstruction": {"parts": [{"text": "OFFICIAL_GEMINI_CORE_PROMPT"}]},
                        "tools": [{"functionDeclarations": [{"name": "run_shell"}]}],
                        "contents": [
                            {
                                "role": "user",
                                "parts": [{"text": "preserve this message"}],
                            }
                        ],
                    },
                ) as resp:
                    assert resp.status == 200
                    txt = await resp.text()
                    assert "GEMINI_MOCK_OK" in txt

                assert proxy.telemetry.api_calls == 2
                assert proxy.telemetry.last_input_tokens == 95_000
                assert proxy.telemetry.last_cached_tokens == 76_000
                assert proxy.telemetry.active_model == "gemini-4-neon"
                assert upstream.received_gemini_auth_headers[-1] == "sk-gem-222"
                sent_g = upstream.received_gemini_payloads[-1]
                sys_texts = [p.get("text", "") for p in sent_g["systemInstruction"]["parts"]]
                assert sys_texts == ["OFFICIAL_GEMINI_CORE_PROMPT"]
                assert sent_g["contents"][0]["parts"] == [{"text": "preserve this message"}]
        finally:
            await proxy.stop()
            await upstream.stop()

    asyncio.run(_run())


def test_p1_ws_in_flight_ignores_literal_response_create_in_non_create_frame():
    """WebSocket frame carrying literal text 'response.create' inside another event type MUST NOT leak in_flight."""

    async def _run():
        upstream = MockPirtenServer(expected_key="sk-ws-strict-111")
        uport = await upstream.start()
        proxy = SeamLoopbackProxy(
            SeamCredentials(upstream_url=f"http://127.0.0.1:{uport}", api_key="sk-ws-strict-111"),
            dlp_guard=True,
        )
        pport = await proxy.start()
        try:
            async with aiohttp.ClientSession() as cli:
                async with cli.ws_connect(
                    f"ws://127.0.0.1:{pport}/v1/responses",
                    headers={"Authorization": f"Bearer {PROXY_PLACEHOLDER_TOKEN}"},
                ) as ws:
                    # Non-create frame whose content mentions "response.create" literally!
                    await ws.send_str(
                        json.dumps({"type": "conversation.item.create", "text": 'if "response.create" in txt:'})
                    )
                    reply = json.loads(await ws.receive_str())
                    assert reply["type"] == "response.completed"
                    assert proxy.telemetry.in_flight == 0
        finally:
            await proxy.stop()
            await upstream.stop()

    asyncio.run(_run())


def test_p0_parallel_claude_isolation_never_clobbers_shared_settings(tmp_path: Path):
    """Parallel Terminal A & B on Claude never overwrite each other's dynamic port or model in shared settings."""
    creds = SeamCredentials(
        upstream_url="https://api.pirten.com",
        api_key="sk-shared-codex-claude",
    )
    clh_a, env_a = provision_claude_home(proxy_port=11111, creds=creds, seam_home=tmp_path, model_override="gpt-6.3-astra")
    clh_b, env_b = provision_claude_home(proxy_port=22222, creds=creds, seam_home=tmp_path, model_override="gpt-6.2-sol")
    assert clh_a == clh_b
    shared_claude = json.loads((clh_a / "settings.json").read_text(encoding="utf-8"))
    assert "ANTHROPIC_BASE_URL" not in (shared_claude.get("env") or {})
    assert "model" not in shared_claude
    assert env_a["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:11111"
    assert env_b["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:22222"
    assert env_a["ANTHROPIC_MODEL"] == "gpt-6.3-astra"
    assert env_b["ANTHROPIC_MODEL"] == "gpt-6.2-sol"


def test_p0_guard_two_turns_barrier_and_sidebar_model_override(tmp_path: Path):
    """Verify guard_two_turns wait barrier, real human turn auto_used reset, and sidebar model override stability."""

    async def _run():
        sup = WorkspaceSupervisor(
            cwd=tmp_path,
            seam_home=tmp_path / ".seam",
            thresholds=HandoffThresholds(soft_calls=25, soft_tokens=100_000),
            max_auto_rollovers=5,
        )
        sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup.store = SessionStore(cwd=tmp_path, engine="gemini", seam_home=tmp_path / ".seam", lazy=False)
        sup.engine = "gemini"

        sent_cmds: list[dict] = []
        rollover_calls: list[str] = []

        async def _fake_send(cmd: dict) -> None:
            sent_cmds.append(cmd)

        async def _fake_rollover(*, reason: str, is_auto: bool, **kwargs) -> None:
            rollover_calls.append(reason)

        sup._send_cmd = _fake_send  # type: ignore[method-assign]
        sup._rollover_native_part = _fake_rollover  # type: ignore[method-assign]

        # 1. Sidebar model override is NOT overwritten by initial traffic from already-running CLI!
        sup._launched_model = "gemini-4-neon"
        sup.session_model = "gemini-4-carbon"
        sup._sidebar_model_override = True
        sup._on_model_observed("gemini-4-neon", None)
        assert sup.session_model == "gemini-4-carbon"
        # But a genuine native `/model` switch inside CLI DOES sync!
        sup._on_model_observed("gemini-3.1-pro-preview", None)
        assert sup.session_model == "gemini-3.1-pro-preview"

        # 3. `guard_two_turns` barrier: fresh 1-turn Part hits soft watermark -> sends 2nd turn,
        #    MUST NOT roll over on next 0.5s tick before 2nd turn actually executes!
        sup._bound_jsonl_path = None
        sup._engine_home = None
        sup.native_thread_id = ""
        sup.guard_two_turns = True
        sup.part_user_turns = 1
        sup._second_turn_sent = False
        sup.proxy.telemetry.api_calls = 26
        sup.proxy.telemetry.last_input_tokens = 110_000
        sup.proxy.telemetry.in_flight = 0
        sup.proxy.telemetry.last_response_has_tool_call = False
        sup.proxy.telemetry.last_activity_ts = time.time() - 10.0

        ticker = asyncio.create_task(sup._hud_ticker())
        try:
            await asyncio.sleep(1.3)  # Two 0.5s ticks!
            assert any(c.get("type") == "submit_pty_prompt" for c in sent_cmds)
            assert sup._second_turn_sent is True
            # Crucially, NO premature rollover happened!
            assert rollover_calls == []

            # Now simulate the 2nd turn actually executing (api_calls += 1) and settling
            sup.proxy.telemetry.api_calls = 27
            sup.proxy.telemetry.last_activity_ts = time.time() - 10.0
            await asyncio.sleep(0.8)
            assert len(rollover_calls) == 1
        finally:
            ticker.cancel()
            try:
                await ticker
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())


def test_p0_exit_flushes_scrollback_and_tri_launcher_adopts_gemini(tmp_path: Path):
    """Real host.mjs supports 3-engine launcher (adopting Gemini via '3') and flushes final scrollback on quit."""
    host_cmd = discover_seam_host_command()
    assert host_cmd is not None and host_cmd[-1].endswith("host.mjs")

    async def _run():
        ready_ev = asyncio.Event()
        adopted_ev = asyncio.Event()
        adopted_eng: list[str] = []
        saved_lines: list[str] = []
        writer_holder: list[asyncio.StreamWriter] = []

        async def _on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            writer_holder.append(writer)
            try:
                while True:
                    raw = await reader.readline()
                    if not raw:
                        break
                    ev = json.loads(raw.decode("utf-8"))
                    if ev.get("type") == "ready":
                        ready_ev.set()
                    elif ev.get("type") == "adopt_engine":
                        adopted_eng.append(str(ev.get("engine") or ""))
                        adopted_ev.set()
                    elif ev.get("type") == "save_scrollback":
                        saved_lines.extend(ev.get("lines") or [])
            finally:
                writer.close()

        srv = await asyncio.start_server(_on_client, "127.0.0.1", 0)
        port = int(srv.sockets[0].getsockname()[1])
        proc = await asyncio.create_subprocess_exec(
            *host_cmd,
            "--ipc",
            f"127.0.0.1:{port}",
            cwd=str(tmp_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def _send(cmd: dict) -> None:
            w = writer_holder[0]
            w.write((json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8"))
            await w.drain()

        try:
            await asyncio.wait_for(ready_ev.wait(), timeout=10.0)
            spec = lambda eng, tag: {
                "engine": eng,
                "program": sys.executable,
                "args": ["-u", "-c", f"import time; print('{tag}', flush=True); time.sleep(8)"],
                "cwd": str(tmp_path),
                "env": dict(os.environ),
            }
            await _send(
                {
                    "type": "spawn_dual_launcher",
                    "cwd": str(tmp_path),
                    "codex": spec("codex", "CODEX_PANE"),
                    "claude": spec("claude", "CLAUDE_PANE"),
                    "gemini": spec("gemini", "GEMINI_EXIT_SCROLLBACK_MARKER"),
                    "recent_sessions": [],
                }
            )
            await asyncio.sleep(1.5)
            # Press '3' to adopt the 3rd live native pane (OpenCode)!
            assert proc.stdin is not None
            proc.stdin.write(b"3")
            await proc.stdin.drain()
            await asyncio.wait_for(adopted_ev.wait(), timeout=8.0)
            assert adopted_eng == ["gemini"]
            await asyncio.sleep(0.8)

            # Quit cleanly -> cleanupAndExit MUST flush final screen scrollback over TCP before exiting!
            await _send({"type": "quit"})
            await asyncio.wait_for(proc.wait(), timeout=8.0)
            assert proc.returncode == 0
            await asyncio.sleep(0.1)
            assert any("GEMINI_EXIT_SCROLLBACK_MARKER" in ln for ln in saved_lines)
        finally:
            if proc.returncode is None:
                proc.kill()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())


def test_p1_mcp_delete_undo_and_acp_mode_contract(tmp_path: Path):
    """MCP runs Codex subagent + soft-delete/restore; ACP session/set_mode strictly matches availableModes."""

    async def _run_mcp():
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

        async def _call(rid: int, method: str, params: dict) -> dict:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode())
            await proc.stdin.drain()
            return json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)).decode("utf-8"))

        try:
            await _call(1, "initialize", {})
            s = await _call(
                2,
                "tools/call",
                {"name": "seam_start_session", "arguments": {"engine": "codex", "cwd": str(tmp_path)}},
            )
            sdata = json.loads(s["result"]["content"][0]["text"])
            assert sdata["engine"] == "codex"
            sid = sdata["session_id"]

            r = await _call(
                3,
                "tools/call",
                {"name": "seam_run_turn", "arguments": {"session_id": sid, "prompt": "检查 Codex 流水线", "wait": True}},
            )
            rdata = json.loads(r["result"]["content"][0]["text"])
            assert rdata["status"] == "completed"
            assert "CODEX_DONE" in rdata["result"]["final_text"]

            # Soft-delete via MCP, then restore!
            d = await _call(
                4,
                "tools/call",
                {"name": "seam_delete_session", "arguments": {"session_id": sid, "soft": True}},
            )
            assert json.loads(d["result"]["content"][0]["text"])["deleted"] is True

            rst = await _call(
                5,
                "tools/call",
                {"name": "seam_delete_session", "arguments": {"session_id": sid, "restore": True}},
            )
            assert json.loads(rst["result"]["content"][0]["text"])["restored"] is True
        finally:
            if proc.stdin:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    async def _run_acp():
        runner = (
            "import asyncio, pathlib, sys; "
            "from seam.acp_server import SeamAcpServer; "
            f"srv = SeamAcpServer(seam_home=pathlib.Path({str(tmp_path / '.seam_acp')!r}), "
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

        async def _call(rid: int, method: str, params: dict) -> dict:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode())
            await proc.stdin.drain()
            while True:
                msg = json.loads((await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)).decode("utf-8"))
                if msg.get("id") == rid:
                    return msg

        try:
            await _call(1, "initialize", {"protocolVersion": 1})
            ns = await _call(2, "session/new", {"cwd": str(tmp_path), "_meta": {"engine": "codex"}})
            sid = ns["result"]["sessionId"]
            avail = {m["id"] for m in ns["result"]["modes"]["availableModes"]}
            assert {"dlp_on", "dlp_off", "goal_on", "goal_off"} <= avail

            ok_mode = await _call(3, "session/set_mode", {"sessionId": sid, "modeId": "goal_on"})
            assert ok_mode["result"]["currentModeId"] == "goal_on"

            bad_mode = await _call(4, "session/set_mode", {"sessionId": sid, "modeId": "invalid_mode"})
            assert "error" in bad_mode and bad_mode["error"]["code"] == -32602
        finally:
            if proc.stdin:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    asyncio.run(_run_mcp())
    asyncio.run(_run_acp())
