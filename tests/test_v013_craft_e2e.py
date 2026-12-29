"""Offline E2E tests for seam v0.1.3 master-grade craft & reliability guarantees."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import aiohttp

from seam.config import discover_seam_host_command
from seam.handoff import (
    build_invisible_rollover_instructions,
    build_second_turn_closing_prompt,
    build_visible_continuation_phrase,
    extract_or_synthesize_handoff,
)
from seam.isolation import PROXY_PLACEHOLDER_TOKEN, SeamCredentials
from seam.proxy import SeamLoopbackProxy
from seam.store import (
    SessionStore,
    delete_session_globally,
    list_all_sessions,
    restore_deleted_session,
)
from tests.mock_pirten import MockPirtenServer

MOCK_CODEX = Path(__file__).parent / "mock_codex_server.py"
MOCK_CLAUDE = Path(__file__).parent / "mock_claude_cli.py"


def test_proxy_live_model_and_effort_sniffing_ignores_background_micro_calls():
    """Proxy sniffs model & reasoning effort changes from native /model while ignoring Claude helper micro-calls."""

    async def _run():
        upstream = MockPirtenServer(expected_key="sk-sniff-key-111")
        uport = await upstream.start()
        observed: list[tuple[str | None, str | None]] = []
        proxy = SeamLoopbackProxy(
            SeamCredentials(
                upstream_url=f"http://127.0.0.1:{uport}", api_key="sk-sniff-key-111",
                claude_upstream_url=f"http://127.0.0.1:{uport}", claude_api_key="sk-sniff-key-111",
            ),
            dlp_guard=True,
            on_model_observed=lambda m, e: observed.append((m, e)),
        )
        pport = await proxy.start()
        try:
            async with aiohttp.ClientSession() as cli:
                # 1. Native Codex switches to gpt-6.2-sol + medium reasoning effort
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/responses",
                    headers={"Authorization": f"Bearer {PROXY_PLACEHOLDER_TOKEN}"},
                    json={
                        "model": "gpt-6.2-sol",
                        "reasoning": {"effort": "medium"},
                        "input": [{"type": "message", "content": "hello"}],
                    },
                ) as resp:
                    assert resp.status == 200
                    await resp.text()
                assert proxy.telemetry.active_model == "gpt-6.2-sol"
                assert proxy.telemetry.active_effort == "medium"

                # 2. Proxy reset on rollover preserves observed model & effort!
                proxy.reset_part_telemetry()
                assert proxy.telemetry.active_model == "gpt-6.2-sol"
                assert proxy.telemetry.active_effort == "medium"

                # 3. Claude main turn switches to gpt-6.3-astra
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.3-astra",
                        "max_tokens": 8192,
                        "tools": [{"name": "Bash"}],
                        "output_config": {"effort": "high"},
                        "messages": [{"role": "user", "content": "fix bug"}],
                    },
                ) as resp:
                    assert resp.status == 200
                    await resp.text()
                assert proxy.telemetry.active_model == "gpt-6.3-astra"
                assert proxy.telemetry.active_effort == "high"

                # 4. Tiny Claude title-gen helper micro-call (gpt-6.2-sol, max_tokens=256, no tools) MUST NOT overwrite!
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.2-sol",
                        "max_tokens": 256,
                        "messages": [{"role": "user", "content": "summarize title"}],
                    },
                ) as resp:
                    assert resp.status == 200
                    await resp.text()
                assert proxy.telemetry.active_model == "gpt-6.3-astra"
                assert observed
        finally:
            await proxy.stop()
            await upstream.stop()

    asyncio.run(_run())


def test_goal_vs_free_invisible_handoff_visible_phrase_trash_undo_and_scrollback(tmp_path: Path):
    pkt = extract_or_synthesize_handoff(
        part_index=1,
        status="clean",
        reason="calls=85/85",
        agent_text=(
            "<handoff_packet>\n"
            "  <goal>修复渲染警告</goal>\n"
            "  <anchors>water.gd:120-160</anchors>\n"
            "  <modified_files>water.gd</modified_files>\n"
            "  <verified>pytest exit=0</verified>\n"
            "  <ruled_out>不改资产</ruled_out>\n"
            "  <next_actions>1. 跑通 strict 回归并合并 main</next_actions>\n"
            "</handoff_packet>"
        ),
        cwd=tmp_path,
        commands=[],
        file_changes=[],
    )

    # Goal mode adds <pinned_goal>; Free-flow mode omits <pinned_goal> — identical core pipeline!
    instr_goal = build_invisible_rollover_instructions(pkt, pinned_goal="零警告画质升级并合并 main", dlp_guard=True)
    instr_free = build_invisible_rollover_instructions(pkt, pinned_goal=None, dlp_guard=True)
    assert "<pinned_goal>" in instr_goal and "零警告画质升级并合并 main" in instr_goal
    assert "<handoff_packet" in instr_goal and "<gateway_hygiene>" in instr_goal
    assert "<pinned_goal>" not in instr_free
    assert "<handoff_packet" in instr_free

    # Concise visible phrase carries NO XML wall!
    phrase_goal = build_visible_continuation_phrase(pkt, pinned_goal="零警告画质升级")
    phrase_free = build_visible_continuation_phrase(pkt, pinned_goal=None)
    assert "<handoff_packet" not in phrase_goal and "跑通 strict 回归" in phrase_goal
    assert "<handoff_packet" not in phrase_free and "跑通 strict 回归" in phrase_free

    nudge = build_second_turn_closing_prompt("calls=85/85", pinned_goal="零警告画质升级")
    assert "<handoff_packet>" in nudge and "零警告画质升级" in nudge

    # Undoable Trash Delete + Redacted Multi-Part Scrollback Persistence
    home = tmp_path / ".seam"
    store = SessionStore(cwd=tmp_path, engine="codex", seam_home=home, lazy=False)
    store.set_title("画质专项测试")
    store.record_part({"part_index": 1, "thread_id": "thr_1", "api_calls": 12, "status": "active"})
    store.update_metadata(model="gpt-6.2-sol", effort="high", goal_enabled=True, pinned_goal="零警告")
    store.append_scrollback_lines(["normal line", "leak $env:PGPASSWORD='Secret99'", "── Part 1 → Part 2 ──"])

    loaded_sb = store.read_scrollback_lines()
    assert len(loaded_sb) == 3
    assert "Secret99" not in "\n".join(loaded_sb)

    sid = store.session_id
    delete_session_globally(sid, seam_home=home, soft=True)
    assert list_all_sessions(home, include_legacy=False) == []
    assert (home / "trash" / sid).is_dir()

    restored = restore_deleted_session(sid, seam_home=home)
    assert restored["session_id"] == sid
    assert len(list_all_sessions(home, include_legacy=False)) == 1
    st = store.load_state()
    assert st["model"] == "gpt-6.2-sol" and st["effort"] == "high" and st["goal_enabled"] is True


def test_e2e_zero_flash_double_buffered_seamless_swap_and_scrollback_capture(tmp_path: Path):
    """Real ConPTY host.mjs stages Part 2 in background, captures Part 1 scrollback + divider, and swaps cleanly."""
    host_cmd = discover_seam_host_command()
    assert host_cmd is not None

    async def _run():
        ready_ev = asyncio.Event()
        saved_scrollback_ev = asyncio.Event()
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
                    elif ev.get("type") == "save_scrollback":
                        saved_lines.extend(ev.get("lines") or [])
                        saved_scrollback_ev.set()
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
            # 1. Start Part 1 live process
            await _send(
                {
                    "type": "spawn_pty",
                    "engine": "codex",
                    "session_id": "cx_swap_1",
                    "part_index": 1,
                    "program": sys.executable,
                    "args": ["-c", "import time; print('PART_1_VISIBLE_HISTORY'); time.sleep(5)"],
                    "cwd": str(tmp_path),
                    "env": dict(os.environ),
                    "seamless_swap": False,
                }
            )
            await asyncio.sleep(0.5)

            # 2. Trigger double-buffered seamless_swap to Part 2 (prints native prompt marker '›')
            await _send(
                {
                    "type": "spawn_pty",
                    "engine": "codex",
                    "session_id": "cx_swap_1",
                    "part_index": 2,
                    "program": sys.executable,
                    "args": ["-c", "import time; print('OpenAI Codex'); print('› Part 2 ready'); time.sleep(3)"],
                    "cwd": str(tmp_path),
                    "env": dict(os.environ),
                    "seamless_swap": True,
                    "divider_label": "Part 1 → Part 2 · 上下文已刷新",
                }
            )
            await asyncio.wait_for(saved_scrollback_ev.wait(), timeout=10.0)
            joined = "\n".join(saved_lines)
            assert "PART_1_VISIBLE_HISTORY" in joined
            assert "Part 1 → Part 2" in joined

            await _send({"type": "quit"})
            await asyncio.wait_for(proc.wait(), timeout=8.0)
            assert proc.returncode == 0
        finally:
            if proc.returncode is None:
                proc.kill()
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())


def test_e2e_mcp_set_goal_anytime_toggle(tmp_path: Path):
    """MCP external AI can toggle Goal mode and update pinned_goal anytime mid-session."""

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

        async def _call(rid: int, method: str, params: dict) -> dict:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}) + "\n").encode())
            await proc.stdin.drain()
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
            return json.loads(line.decode("utf-8"))

        try:
            await _call(1, "initialize", {})
            s = await _call(
                2,
                "tools/call",
                {"name": "seam_start_session", "arguments": {"engine": "codex", "cwd": str(tmp_path)}},
            )
            sid = json.loads(s["result"]["content"][0]["text"])["session_id"]

            g1 = await _call(
                3,
                "tools/call",
                {"name": "seam_set_goal", "arguments": {"session_id": sid, "enabled": True, "pinned_goal": "上线零警告版本"}},
            )
            g1_data = json.loads(g1["result"]["content"][0]["text"])
            assert g1_data["goal_enabled"] is True and g1_data["pinned_goal"] == "上线零警告版本"

            g2 = await _call(
                4,
                "tools/call",
                {"name": "seam_set_goal", "arguments": {"session_id": sid, "enabled": False}},
            )
            assert json.loads(g2["result"]["content"][0]["text"])["goal_enabled"] is False

            await _call(5, "tools/call", {"name": "seam_close_session", "arguments": {"session_id": sid}})
        finally:
            if proc.stdin:
                proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=5.0)

    asyncio.run(_run())
