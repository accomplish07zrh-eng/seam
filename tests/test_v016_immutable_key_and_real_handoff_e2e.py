"""Offline E2E regression tests for seam v0.1.6:
1. Immutable per-Part `prompt_cache_key` + `session_id` header across Claude `ToolSearch` / system-prompt updates.
2. Full-file JSONL parsing (never dropping Turn #1 past 300 lines / 36 entries) + strict `expected_session_id` non-fallthrough.
3. Genuine closing-AI `<handoff_packet>` + `<opening_line>` turn BEFORE rollover (soft, busy-hard, and manual) — zero boilerplate!
4. Rich JSONL-mined emergency fallback when upstream blocks or closing AI cannot respond.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import aiohttp

from seam.config import HandoffThresholds
from seam.handoff import (
    build_closing_handoff_prompt,
    build_visible_continuation_phrase,
    extract_or_synthesize_handoff,
    find_latest_native_jsonl,
    parse_native_jsonl_summary,
)
from seam.isolation import PROXY_PLACEHOLDER_TOKEN, SeamCredentials
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor
from tests.test_v015_claude_bridge_and_titles_e2e import _ResponsesOnlyMockPirten


def test_claude_bridge_session_key_immutable_across_toolsearch_and_resets_only_on_rollover():
    """`prompt_cache_key` and `session_id` MUST stay identical even when ToolSearch adds tools or system changes."""

    async def _run():
        upstream = _ResponsesOnlyMockPirten(expected_key="sk-pirten-v016")
        uport = await upstream.start()
        proxy = SeamLoopbackProxy(
            SeamCredentials(
                upstream_url="http://127.0.0.1:1", api_key="different-codex-key",
                claude_upstream_url=f"http://127.0.0.1:{uport}", claude_api_key="sk-pirten-v016",
                claude_model="gpt-6.3-astra",
                claude_effort="max",
            ),
            dlp_guard=True,
        )
        pport = await proxy.start()
        try:
            async with aiohttp.ClientSession() as cli:
                # Call 1: initial small tool set + System v1
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.3-astra",
                        "max_tokens": 8192,
                        "stream": False,
                        "system": [{"type": "text", "text": "System prompt v1 initial instructions"}],
                        "tools": [
                            {"name": "Bash", "input_schema": {"type": "object", "properties": {}}},
                            {"name": "ToolSearch", "input_schema": {"type": "object", "properties": {}}},
                        ],
                        "messages": [{"role": "user", "content": "start task"}],
                    },
                ) as r1:
                    assert r1.status == 200

                # Call 2: after ToolSearch dynamically loads 4 new tools + system prompt refreshes!
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.3-astra",
                        "max_tokens": 8192,
                        "stream": False,
                        "system": [{"type": "text", "text": "System prompt v2 completely refreshed mid-session"}],
                        "tools": [
                            {"name": "Bash", "input_schema": {"type": "object", "properties": {}}},
                            {"name": "ToolSearch", "input_schema": {"type": "object", "properties": {}}},
                            {"name": "Edit", "input_schema": {"type": "object", "properties": {}}},
                            {"name": "Write", "input_schema": {"type": "object", "properties": {}}},
                            {"name": "Glob", "input_schema": {"type": "object", "properties": {}}},
                            {"name": "Grep", "input_schema": {"type": "object", "properties": {}}},
                        ],
                        "messages": [{"role": "user", "content": "continue task"}],
                    },
                ) as r2:
                    assert r2.status == 200

                key1 = upstream.responses_payloads[0]["prompt_cache_key"]
                key2 = upstream.responses_payloads[1]["prompt_cache_key"]
                hdr1 = upstream.responses_headers[0].get("session_id")
                hdr2 = upstream.responses_headers[1].get("session_id")
                assert key1 == key2
                assert hdr1 == key1 and hdr2 == key2

                # Intentional Part rollover -> fresh session_key & session_id!
                proxy.reset_part_telemetry()
                async with cli.post(
                    f"http://127.0.0.1:{pport}/v1/messages",
                    headers={"x-api-key": PROXY_PLACEHOLDER_TOKEN},
                    json={
                        "model": "gpt-6.3-astra",
                        "max_tokens": 8192,
                        "stream": False,
                        "tools": [{"name": "Bash", "input_schema": {"type": "object", "properties": {}}}],
                        "messages": [{"role": "user", "content": "part 2 start"}],
                    },
                ) as r3:
                    assert r3.status == 200
                key3 = upstream.responses_payloads[2]["prompt_cache_key"]
                hdr3 = upstream.responses_headers[2].get("session_id")
                assert key3 != key1
                assert hdr3 == key3
        finally:
            await proxy.stop()
            await upstream.stop()

    asyncio.run(_run())


def test_full_jsonl_summary_past_400_lines_and_strict_expected_session_id(tmp_path: Path):
    """Full-file JSONL scanner preserves Turn #1 & counts all real user turns past 400 lines; strict UUID binding never steals sibling files."""
    claude_home = tmp_path / "claude_home"
    proj = claude_home / "projects" / "D--dev"
    proj.mkdir(parents=True)

    # Create a 420-line Claude JSONL for W13
    sid_w13 = "f289eb3d-94b0-45be-b4b7-4d7f76804036"
    lines = [
        json.dumps({"type": "user", "sessionId": sid_w13, "message": {"role": "user", "content": "<local-command-caveat>caveat"}}),
        json.dumps({"type": "user", "sessionId": sid_w13, "message": {"role": "user", "content": "【W13 · 全镇沉浸式动态环境声景】实现声景引擎"}}),
    ]
    for i in range(200):
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "sessionId": sid_w13,
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": f"tu_{i}", "name": "Edit", "input": {"file_path": f"godot/audio/sound_{i % 3}.gd"}},
                            {"type": "tool_use", "id": f"tb_{i}", "name": "Bash", "input": {"command": f"pytest tests/test_audio_{i % 2}.py"}},
                        ],
                    },
                }
            )
        )
        lines.append(
            json.dumps(
                {
                    "type": "user",
                    "sessionId": sid_w13,
                    "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"tu_{i}", "content": "ok"}]},
                }
            )
        )
    lines.append(
        json.dumps({"type": "user", "sessionId": sid_w13, "message": {"role": "user", "content": "严格执行，不放宽标准"}})
    )
    lines.append(
        json.dumps({"type": "assistant", "sessionId": sid_w13, "message": {"role": "assistant", "content": [{"type": "text", "text": "已完成声景总线与测试验证"}]}})
    )
    j_w13 = proj / f"{sid_w13}.jsonl"
    j_w13.write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = parse_native_jsonl_summary("claude", j_w13)
    assert summary.session_id == sid_w13
    assert summary.total_user_turns == 2  # Never truncated down to 1!
    assert "【W13 · 全镇沉浸式动态环境声景】" in summary.first_user_prompt
    assert summary.last_user_prompt == "严格执行，不放宽标准"
    assert "godot/audio/sound_0.gd" in summary.touched_files
    assert any("pytest tests/test_audio_" in c["command"] for c in summary.recent_commands)
    assert any("【W13" in e["text"] for e in summary.entries if e["role"] == "user")

    # Strict expected_session_id: sibling terminal waiting for its own brand-new UUID MUST get None (NEVER steal W13!)
    missing = find_latest_native_jsonl(
        "claude",
        claude_home,
        expected_session_id="aaaaaaaa-1111-2222-3333-444444444444",
    )
    assert missing is None
    matched = find_latest_native_jsonl("claude", claude_home, expected_session_id=sid_w13)
    assert matched == j_w13

    # Codex 400-line JSONL with <environment_context> + 1 real turn + apply_patch -> total_user_turns == 1!
    cx_path = tmp_path / "codex_long.jsonl"
    cx_lines = [
        json.dumps({"type": "session_meta", "payload": {"id": "01a2baaa-3723-7502-859f-6e3b4edd105a"}}),
        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context><cwd>D:\\dev</cwd></environment_context>"}]}}),
        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "【W01 · NPC 全动作手术室】精修坐姿与道具握持"}]}}),
    ]
    for i in range(180):
        cx_lines.append(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call",
                        "name": "apply_patch",
                        "input": "*** Begin Patch\n*** Update File: godot/npc/pose_audit.gd\n@@\n*** End Patch",
                    },
                }
            )
        )
        cx_lines.append(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": json.dumps({"command": "godot --headless --script tests/npc_pose.gd"}),
                    },
                }
            )
        )
    cx_lines.append(
        json.dumps(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "新版审计已跑过少年和奶奶的全部动作，均无失败项。"}],
                },
            }
        )
    )
    cx_path.write_text("\n".join(cx_lines) + "\n", encoding="utf-8")
    cx_sum = parse_native_jsonl_summary("codex", cx_path)
    assert cx_sum.total_user_turns == 1
    assert "【W01 · NPC 全动作手术室】" in cx_sum.first_user_prompt
    assert "godot/npc/pose_audit.gd" in cx_sum.touched_files
    assert any("npc_pose.gd" in c["command"] for c in cx_sum.recent_commands)

    # Emergency fallback (no <handoff_packet>) keeps rich mined XML invisibly, and uses crisp standard left-pane phrasing!
    fb_pkt = extract_or_synthesize_handoff(
        part_index=1,
        status="error_recovery",
        reason="upstream_400(limit)",
        agent_text=cx_sum.last_assistant_text,
        cwd=tmp_path,
        commands=cx_sum.recent_commands,
        file_changes=[],
        last_user_prompt=cx_sum.last_user_prompt,
        first_user_prompt=cx_sum.first_user_prompt,
        touched_files=cx_sum.touched_files,
    )
    assert fb_pkt.synthesized is True
    assert "【W01" in fb_pkt.goal
    assert "godot/npc/pose_audit.gd" in fb_pkt.modified_files
    assert "npc_pose.gd" in fb_pkt.verified
    fb_phrase = build_visible_continuation_phrase(fb_pkt)
    assert "承接上段进度，继续：承接上段进度" not in fb_phrase
    assert "脱敏轨迹" in fb_phrase and len(fb_phrase) <= 80


def test_normal_multiturn_and_busy_hard_rollover_always_ask_closing_ai_for_real_handoff(tmp_path: Path):
    """Even when user_turns >= 2 (or busy at hard_calls with user_turns == 1), seam ALWAYS asks the closing AI to write `<handoff_packet>` + `<opening_line>` first."""

    async def _run():
        # Single-line closing prompt check (never breaks TUI bracketed paste!)
        closing_prompt = build_closing_handoff_prompt("calls=85/85", pinned_goal="雾汀镇 W01")
        assert "\n" not in closing_prompt and "\r" not in closing_prompt
        assert "<opening_line>" in closing_prompt and "<handoff_packet>" in closing_prompt

        # Case 1: Normal 2-turn Codex session reaching soft watermark -> MUST ask closing AI first, then extract real `<opening_line>`!
        seam_home = tmp_path / ".seam"
        codex_sess_dir = seam_home / "codex_home" / "sessions" / "2026"
        codex_sess_dir.mkdir(parents=True)
        tid = "01a2baaa-9999-7502-859f-6e3b4edd105a"
        jpath = codex_sess_dir / f"rollout-{tid}.jsonl"
        jpath.write_text(
            "\n".join(
                [
                    json.dumps({"type": "session_meta", "payload": {"id": tid}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "【W01】实现NPC动作审计"}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "补测坐姿旋转"}}),
                    json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": "正在收尾审计脚本"}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        sup = WorkspaceSupervisor(
            cwd=tmp_path,
            seam_home=seam_home,
            initial_engine="codex",
            thresholds=HandoffThresholds(soft_calls=25, soft_tokens=100_000),
            max_auto_rollovers=5,
        )
        sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup.store = SessionStore(cwd=tmp_path, engine="codex", seam_home=seam_home, lazy=False)
        sup._engine_home = seam_home / "codex_home"
        sup.native_thread_id = tid
        sup.part_user_turns = 2

        sent_cmds: list[dict] = []
        spawned_prompts: list[str] = []

        async def _fake_send(cmd: dict) -> None:
            sent_cmds.append(cmd)

        async def _fake_spawn(*, visible_prompt=None, handoff_packet=None, **kwargs) -> None:
            spawned_prompts.append(str(visible_prompt or ""))

        sup._send_cmd = _fake_send  # type: ignore[method-assign]
        sup._spawn_native_pty = _fake_spawn  # type: ignore[method-assign]

        sup.proxy.telemetry.api_calls = 25
        sup.proxy.telemetry.last_input_tokens = 90_000
        sup.proxy.telemetry.in_flight = 0
        sup.proxy.telemetry.last_response_has_tool_call = False
        sup.proxy.telemetry.last_activity_ts = time.time() - 10.0

        ticker = asyncio.create_task(sup._hud_ticker())
        try:
            await asyncio.sleep(0.9)
            submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
            assert len(submits) == 1
            assert "<opening_line>" in submits[0]["text"]
            assert spawned_prompts == []  # Did NOT prematurely cut before closing AI answered!

            # Simulate closing AI writing a REAL `<handoff_packet>` + `<opening_line>` into JSONL!
            ai_handoff_reply = (
                "<handoff_packet>\n"
                "  <opening_line>我已在 wt-w01 完成少年与奶奶的挥手/坐姿审计并通过，下一段请直接跑完老人与少女角色的坐姿旋转回归并提交 feat/w01。</opening_line>\n"
                "  <goal>【W01】完成全 NPC 动作与坐姿精修并提交 feat/w01</goal>\n"
                "  <anchors>D:\\tmp\\wt-w01 分支 feat/w01，godot/npc/pose_audit.gd:120-210</anchors>\n"
                "  <modified_files>godot/npc/pose_audit.gd :: 修复坐姿骨盆偏移</modified_files>\n"
                "  <verified>godot --headless --script tests/npc_pose.gd :: exit=0 (少年/奶奶通过)</verified>\n"
                "  <ruled_out>不改动 town.gd</ruled_out>\n"
                "  <next_actions>1. 运行老人与少女角色坐姿回归 2. 更新 tracks/W01.md 并 commit</next_actions>\n"
                "</handoff_packet>"
            )
            with jpath.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "event_msg", "payload": {"type": "agent_message", "message": ai_handoff_reply}}, ensure_ascii=False) + "\n")

            sup.proxy.telemetry.api_calls = 26
            sup.proxy.telemetry.last_activity_ts = time.time() - 10.0
            await asyncio.sleep(1.0)

            assert len(spawned_prompts) == 1
            assert spawned_prompts[0].startswith("我已在 wt-w01 完成少年与奶奶的挥手/坐姿审计并通过")
            assert "承接上段进度" not in spawned_prompts[0]
            assert sup.last_rollover_summary is not None
            assert sup.last_rollover_summary["synthesized"] is False
            assert sup._last_handoff is not None and sup._last_handoff.synthesized is False
            # Verify persistence round-trip of opening_line in SessionStore
            reloaded = sup.store.load_latest_handoff()
            assert reloaded is not None and reloaded.opening_line.startswith("我已在 wt-w01")
        finally:
            ticker.cancel()
            try:
                await ticker
            except asyncio.CancelledError:
                pass

        # Case 2: Busy agent executing local tool at hard_calls (33) with ONLY 1 user turn (in_flight == 0) -> sends Esc, waits, THEN sends closing prompt!
        sup2 = WorkspaceSupervisor(
            cwd=tmp_path,
            seam_home=seam_home,
            initial_engine="codex",
            thresholds=HandoffThresholds(soft_calls=25, soft_tokens=100_000),  # hard_calls = 33
            max_auto_rollovers=5,
        )
        sup2.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup2.store = SessionStore(cwd=tmp_path, engine="codex", seam_home=seam_home, lazy=False)
        sup2.part_user_turns = 1
        cmds2: list[dict] = []
        submitted_ev2 = asyncio.Event()

        async def _fake_send2(cmd: dict) -> None:
            cmds2.append(cmd)
            if cmd.get("type") == "send_pty_input" and cmd.get("text") == "\x1b":
                sup2.proxy.telemetry.last_response_has_tool_call = False
            elif cmd.get("type") == "submit_pty_prompt":
                submitted_ev2.set()

        sup2._send_cmd = _fake_send2  # type: ignore[method-assign]
        sup2.proxy.telemetry.api_calls = sup2.thresholds.hard_calls
        sup2.proxy.telemetry.in_flight = 0
        sup2.proxy.telemetry.last_response_has_tool_call = True
        sup2.proxy.telemetry.last_activity_ts = time.time()

        ticker2 = asyncio.create_task(sup2._hud_ticker())
        try:
            await asyncio.wait_for(submitted_ev2.wait(), timeout=6.0)
            assert any(c.get("type") == "send_pty_input" and c.get("text") == "\x1b" for c in cmds2)
            assert any(c.get("type") == "submit_pty_prompt" and "<opening_line>" in c.get("text", "") for c in cmds2)
            assert sup2._second_turn_sent is True
        finally:
            ticker2.cancel()
            try:
                await ticker2
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())
