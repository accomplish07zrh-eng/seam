"""Offline E2E regression tests for seam v0.1.4: all P0/P1 design-review fixes + 3rd engine Gemini CLI."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import aiohttp

from seam.config import HandoffThresholds, discover_seam_host_command
from seam.handoff import find_latest_native_jsonl, parse_native_jsonl_entries
from seam.isolation import (
    PROXY_PLACEHOLDER_TOKEN,
    SeamCredentials,
    build_isolated_env,
    provision_claude_home,
    provision_gemini_home,
    verify_global_configs_untouched,
)
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor
from tests.mock_pirten import MockPirtenServer

MOCK_CODEX = Path(__file__).parent / "mock_codex_server.py"
MOCK_CLAUDE = Path(__file__).parent / "mock_claude_cli.py"
MOCK_GEMINI = Path(__file__).parent / "mock_gemini_cli.py"


def test_p0_claude_and_gemini_micro_calls_never_corrupt_context_or_api_calls():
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
                proxy.set_gemini_system_append("<seam_rollover_context>HANDOFF_CARRIED</seam_rollover_context>")
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse&key=LEAKED_Q",
                    headers={"x-goog-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "systemInstruction": {"parts": [{"text": "OFFICIAL_GEMINI_CORE_PROMPT"}]},
                        "tools": [{"functionDeclarations": [{"name": "run_shell"}]}],
                        "contents": [
                            {
                                "role": "user",
                                "parts": [{"text": "run $env:PGPASSWORD='MyRealPgPass99' Authorization: Bearer gemTok"}],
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
                assert "OFFICIAL_GEMINI_CORE_PROMPT" in sys_texts[0]
                assert any("HANDOFF_CARRIED" in t for t in sys_texts)
                assert "MyRealPgPass99" not in json.dumps(sent_g)
                assert "gemTok" not in json.dumps(sent_g)

                # 4. Gemini background micro-call (no tools, maxOutputTokens=256) MUST NOT corrupt 95K!
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1beta/models/gemini-2.5-flash-lite:streamGenerateContent?alt=sse",
                    headers={"x-goog-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "generationConfig": {"maxOutputTokens": 256},
                        "contents": [{"role": "user", "parts": [{"text": "classify"}]}],
                    },
                ) as resp:
                    assert resp.status == 200
                    await resp.text()
                assert proxy.telemetry.api_calls == 2
                assert proxy.telemetry.last_input_tokens == 95_000
                assert proxy.telemetry.active_model == "gemini-4-neon"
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


def test_p0_parallel_claude_and_gemini_isolation_never_clobbers_shared_settings(tmp_path: Path):
    """Parallel Terminal A & B on Claude/Gemini never overwrite each other's dynamic port or model in shared settings."""
    creds = SeamCredentials(
        upstream_url="https://api.pirten.com",
        api_key="sk-shared-codex-claude",
        gemini_api_key="sk-separate-gemini-secret",
        gemini_model="gemini-4-neon",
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

    gh_a, genv_a = provision_gemini_home(proxy_port=33333, creds=creds, seam_home=tmp_path, model_override="gemini-4-neon")
    gh_b, genv_b = provision_gemini_home(proxy_port=44444, creds=creds, seam_home=tmp_path, model_override="gemini-4-carbon")
    assert gh_a == gh_b
    shared_gem = (gh_a / ".gemini" / "settings.json").read_text(encoding="utf-8")
    assert "33333" not in shared_gem and "44444" not in shared_gem
    assert creds.gemini_api_key not in shared_gem
    assert genv_a["GOOGLE_GEMINI_BASE_URL"] == "http://127.0.0.1:33333"
    assert genv_b["GOOGLE_GEMINI_BASE_URL"] == "http://127.0.0.1:44444"
    assert genv_a["GEMINI_API_KEY"] == PROXY_PLACEHOLDER_TOKEN
    assert genv_a["GEMINI_CLI_HOME"] == str(gh_a)

    # Ambient GEMINI_/GOOGLE_ env vars are stripped by build_isolated_env
    old = os.environ.get("GEMINI_API_KEY")
    os.environ["GEMINI_API_KEY"] = "sk-ambient-leak"
    try:
        merged = build_isolated_env({"CODEX_HOME": str(tmp_path / "codex_home")})
        assert "GEMINI_API_KEY" not in merged
    finally:
        if old is None:
            os.environ.pop("GEMINI_API_KEY", None)
        else:
            os.environ["GEMINI_API_KEY"] = old

    iso = verify_global_configs_untouched(tmp_path)
    assert iso["gemini_isolated"] is True


def test_p0_guard_two_turns_barrier_human_turn_resets_auto_used_and_sidebar_model_override(tmp_path: Path):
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
        sup._engine_home = tmp_path / ".seam" / "gemini_home"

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

        # 2. Gemini JSONL skips `<session_context>` preamble and real human turn resets `auto_used` to 0!
        g_chats = sup._engine_home / ".gemini" / "tmp" / "proj" / "chats"
        g_chats.mkdir(parents=True)
        sid = "1aa16352-8917-412f-803d-d8f6d0c32c73"
        jpath = g_chats / f"session-2026-12-28T02-06-{sid[:8]}.jsonl"
        jpath.write_text(
            "\n".join(
                [
                    json.dumps({"sessionId": sid, "kind": "main"}),
                    json.dumps({"type": "user", "content": [{"text": "<session_context>\nauto context"}]}),
                    json.dumps({"type": "user", "content": [{"text": "承接上段进度，继续修复"}]}),
                    json.dumps({"type": "gemini", "content": [{"text": "done part"}]}),
                    json.dumps({"type": "user", "content": [{"text": "真人下发的新需求：加单元测试"}]}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        found = find_latest_native_jsonl("gemini", sup._engine_home, expected_session_id=sid)
        assert found == jpath
        parsed_sid, entries = parse_native_jsonl_entries("gemini", jpath)
        assert parsed_sid == sid
        user_entries = [e for e in entries if e["role"] == "user"]
        assert len(user_entries) == 2
        assert all(not e["text"].startswith("<session_context>") for e in user_entries)

        sup.native_thread_id = sid
        sup.auto_used = 4
        sup.part_user_turns = 1
        sup._part_auto_user_turns = 1
        sup._sync_native_jsonl_metadata()
        assert sup.part_user_turns == 2
        assert sup.auto_used == 0  # Reset by real human turn!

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
            # Press '3' to adopt the 3rd live native pane (Gemini CLI)!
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


def test_p1_mcp_gemini_delete_undo_and_acp_mode_contract(tmp_path: Path):
    """MCP runs Gemini subagent + soft-delete/restore; ACP session/set_mode strictly matches availableModes."""

    async def _run_mcp():
        runner = (
            "import asyncio, pathlib, sys; "
            "from seam.mcp_server import SeamMcpServer; "
            f"srv = SeamMcpServer(seam_home=pathlib.Path({str(tmp_path / '.seam')!r}), "
            f"codex_cmd=[sys.executable, '-u', {str(MOCK_CODEX)!r}], "
            f"claude_cmd=[sys.executable, '-u', {str(MOCK_CLAUDE)!r}], "
            f"gemini_cmd=[sys.executable, '-u', {str(MOCK_GEMINI)!r}]); "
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
                {"name": "seam_start_session", "arguments": {"engine": "gemini", "cwd": str(tmp_path)}},
            )
            sdata = json.loads(s["result"]["content"][0]["text"])
            assert sdata["engine"] == "gemini"
            sid = sdata["session_id"]

            r = await _call(
                3,
                "tools/call",
                {"name": "seam_run_turn", "arguments": {"session_id": sid, "prompt": "检查 Gemini 流水线", "wait": True}},
            )
            rdata = json.loads(r["result"]["content"][0]["text"])
            assert rdata["status"] == "completed"
            assert "GEMINI_DONE" in rdata["result"]["final_text"]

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
