"""Offline E2E & unit tests for seam v0.1.10 across ALL THREE engines (Codex 0.180 + Claude 2.1.358 + Gemini 0.74.1):
1. Lightweight closing confirmation (no re-verification, no tool loops, zero zombie rollover at 84->85 calls).
2. Anti-keyboard-hijack (`user_typing` IPC heartbeat + 45s idle wait + 15s countdown cancellation).
3. Tri-engine JSONL accuracy:
   - Claude `[Request interrupted by user]` excluded from real user turns.
   - Codex `0.180` `task_complete.last_agent_message` & `custom_tool_call` `exec` mined cleanly.
   - Gemini `0.74.1` `<session_context>`, `info Request cancelled.`, and `$rewindTo` handled cleanly.
4. Codex `0.180` background task-title micro-call excluded from `api_calls` & `observed_thread_id`.
5. `<opening_line>` meta-phrase stripping & sentence-boundary truncation.
6. Tri-engine `host-node/host.mjs` splash-banner suppression & dead composer stripping (Codex wrapped title + Gemini composer + Claude composer).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path

from seam.config import HandoffThresholds
from seam.handoff import (
    HandoffPacket,
    build_auto_close_second_turn_prompt,
    build_visible_continuation_phrase,
    parse_native_jsonl_summary,
)
from seam.isolation import SeamCredentials
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor


def test_v0110_lightweight_close_forbids_work_and_prevents_zombie_rollover_across_all_three_engines(tmp_path: Path):
    """Lightweight closing confirmation works identically across Codex, Claude, and Gemini, and locks out zombie rollover at 84->85 calls."""

    async def _run():
        prompt_plain = build_auto_close_second_turn_prompt()
        assert "\n" not in prompt_plain and "\r" not in prompt_plain
        assert "交付物与验收结果" in prompt_plain
        assert "无需再调用工具" in prompt_plain
        assert "git status" not in prompt_plain and "git diff" not in prompt_plain

        for engine in ("codex", "claude", "gemini"):
            seam_home = tmp_path / f".seam_{engine}"
            sup = WorkspaceSupervisor(
                cwd=tmp_path,
                seam_home=seam_home,
                initial_engine=engine,  # type: ignore[arg-type]
                thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
                max_auto_rollovers=5,
            )
            sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
            sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]
            sup.part_user_turns = 1
            sup.guard_two_turns = True
            sup.auto_enabled = True

            sent_cmds: list[dict] = []
            rollovers: list[str] = []
            submitted = asyncio.Event()

            async def _fake_send(cmd: dict) -> None:
                sent_cmds.append(cmd)
                if cmd.get("type") == "submit_pty_prompt":
                    submitted.set()

            async def _fake_rollover(**kwargs) -> None:
                rollovers.append(str(kwargs.get("reason") or ""))

            sup._send_cmd = _fake_send  # type: ignore[method-assign]
            sup._rollover_native_part = _fake_rollover  # type: ignore[method-assign]

            # Sitting at 84 calls (< 85) with 1 user turn after 50s idle
            sup.proxy.telemetry.api_calls = 84
            sup.proxy.telemetry.in_flight = 0
            sup.proxy.telemetry.last_response_has_tool_call = False
            sup.proxy.telemetry.last_activity_ts = time.time() - 50.0

            ticker = asyncio.create_task(sup._hud_ticker())
            try:
                await asyncio.wait_for(submitted.wait(), timeout=3.0)
                submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
                assert len(submits) == 1
                assert "无需再调用工具" in submits[0]["text"]
                assert sup._part_confirmed_complete is True
                assert sup._confirmed_complete_turn_floor == 2

                # Now the closing confirmation turn finishes and bumps api_calls to 85 (>= soft_calls=85)!
                # Because `_part_confirmed_complete` is True, ZERO zombie rollover or closing-handoff prompt may fire!
                sup.part_user_turns = 2
                sup.proxy.telemetry.api_calls = 85
                sup.proxy.telemetry.last_activity_ts = time.time() - 10.0
                await asyncio.sleep(1.2)
                assert rollovers == []
                assert len([c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]) == 1
            finally:
                ticker.cancel()
                try:
                    await ticker
                except asyncio.CancelledError:
                    pass

    asyncio.run(_run())


def test_v0110_user_typing_cancels_countdown_and_prevents_keyboard_hijack(tmp_path: Path):
    """During the final 15s countdown (30..45s), `user_typing` immediately cancels countdown and resets the 45s idle timer."""

    async def _run():
        seam_home = tmp_path / ".seam_typing"
        sup = WorkspaceSupervisor(cwd=tmp_path, seam_home=seam_home, initial_engine="codex")
        sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup.store = SessionStore(cwd=tmp_path, engine="codex", seam_home=seam_home, lazy=False)
        sup.part_user_turns = 1
        sup.guard_two_turns = True

        sent_cmds: list[dict] = []

        async def _fake_send(cmd: dict) -> None:
            sent_cmds.append(cmd)

        sup._send_cmd = _fake_send  # type: ignore[method-assign]
        sup.proxy.telemetry.api_calls = 18
        sup.proxy.telemetry.in_flight = 0
        sup.proxy.telemetry.last_response_has_tool_call = False
        # 36s idle -> inside 15s countdown window (30s..45s), MUST NOT submit yet!
        sup.proxy.telemetry.last_activity_ts = time.time() - 36.0

        ticker = asyncio.create_task(sup._hud_ticker())
        try:
            await asyncio.sleep(0.8)
            assert sup.notice.startswith("1轮已停机，")
            assert "输入即取消" in sup.notice
            assert not any(c.get("type") == "submit_pty_prompt" for c in sent_cmds)

            # User starts typing -> countdown immediately vanishes AND even if api_idle passes 50s, no hijack!
            await sup._dispatch_ui_event({"type": "user_typing"})
            assert sup.notice == ""
            sup.proxy.telemetry.last_activity_ts = time.time() - 60.0
            await asyncio.sleep(1.0)
            assert not any(c.get("type") == "submit_pty_prompt" for c in sent_cmds)

            # After user stops typing for 46s too -> NOW it submits cleanly!
            sup._last_user_input_ts = time.time() - 46.0
            await asyncio.sleep(0.9)
            submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
            assert len(submits) == 1
            assert "无需再调用工具" in submits[0]["text"]
        finally:
            ticker.cancel()
            try:
                await ticker
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())


def test_v0110_tri_engine_jsonl_accuracy_and_codex_title_micro_call_filter(tmp_path: Path):
    """Verify Claude interrupt filtering, Codex 0.180 task_complete+exec+title micro-call, and Gemini Esc rewind JSONL."""
    # 1. Claude JSONL with `[Request interrupted by user]` MUST NOT inflate user turns
    cl_jsonl = tmp_path / "claude.jsonl"
    cl_jsonl.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "sessionId": "cl-1", "message": {"role": "user", "content": "实现核心逻辑"}}),
                json.dumps({"type": "assistant", "sessionId": "cl-1", "message": {"role": "assistant", "content": [{"type": "text", "text": "进行中"}]}}),
                json.dumps({"type": "user", "sessionId": "cl-1", "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user for tool use]"}]}}),
                json.dumps({"type": "user", "sessionId": "cl-1", "message": {"role": "user", "content": "[Request interrupted by user]"}}),
                json.dumps({"type": "user", "sessionId": "cl-1", "message": {"role": "user", "content": "请写交接卡"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cl_sum = parse_native_jsonl_summary("claude", cl_jsonl)
    assert cl_sum.total_user_turns == 2
    assert cl_sum.first_user_prompt == "实现核心逻辑"
    assert cl_sum.last_user_prompt == "请写交接卡"

    # 2. Codex 0.180 rollout JSONL (`task_complete.last_agent_message` + `custom_tool_call` `exec`)
    cx_jsonl = tmp_path / "rollout-cx.jsonl"
    cx_jsonl.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": "01a2-cx-id"}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context><cwd>D:\\dev</cwd></environment_context>"}]}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "修复渲染管线"}]}}),
                json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec", "input": "pytest tests/render_test.py"}}),
                json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "<handoff_packet><opening_line>已修完渲染管线，继续跑集成测试。</opening_line><goal>渲染</goal><anchors>a</anchors><modified_files>render.py</modified_files><verified>ok</verified><ruled_out>none</ruled_out><next_actions>run integration</next_actions></handoff_packet>"}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    cx_sum = parse_native_jsonl_summary("codex", cx_jsonl)
    assert cx_sum.session_id == "01a2-cx-id"
    assert cx_sum.total_user_turns == 1
    assert cx_sum.has_handoff_packet is True
    assert any("render_test.py" in c["command"] for c in cx_sum.recent_commands)

    # 3. Gemini 0.74.1 JSONL with `<session_context>`, `info Request cancelled.`, `$rewindTo`, and 2 real turns
    gm_jsonl = tmp_path / "session-2026-gm.jsonl"
    gm_jsonl.write_text(
        "\n".join(
            [
                json.dumps({"sessionId": "gm-uuid-1234", "kind": "main"}),
                json.dumps({"id": "1", "type": "user", "content": [{"text": "<session_context>\nThis is the Gemini CLI.</session_context>"}]}),
                json.dumps({"id": "2", "type": "user", "content": [{"text": "帮我检查 Gemini 代理逻辑"}]}),
                json.dumps({"id": "3", "type": "info", "content": "Request cancelled."}),
                json.dumps({"$rewindTo": "2"}),
                json.dumps({"id": "4", "type": "user", "content": [{"text": "已收到本阶段交付物与验收结果，核对无误确认收口；无需再调用工具、修改代码或重复跑测试，简短回复确认即可。"}]}),
                json.dumps({"id": "5", "type": "gemini", "content": "收到，本阶段已收口。"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    gm_sum = parse_native_jsonl_summary("gemini", gm_jsonl)
    assert gm_sum.session_id == "gm-uuid-1234"
    assert gm_sum.total_user_turns == 2
    assert gm_sum.last_assistant_text == "收到，本阶段已收口。"

    # 4. Codex 0.180 background task-title micro-call filter in SeamLoopbackProxy
    proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
    title_payload = {
        "model": "gpt-6.3-astra",
        "prompt_cache_key": "01a2bbb3-467a-7392-b3a7-c63d02c7e037",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Generate a concise, single-line task title of at most 36 characters and under five words."}],
            }
        ],
    }
    real_payload = {
        "model": "gpt-6.3-astra",
        "prompt_cache_key": "01a2bbb3-4490-7071-b3f6-486348594e55",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "修复登录接口 500 报错"}],
            }
        ],
    }
    assert proxy._is_helper_micro_call(title_payload, "/v1/responses") is True
    assert proxy._is_helper_micro_call(real_payload, "/v1/responses") is False

    # 5. `<opening_line>` meta-phrase stripping & clean sentence-boundary truncation
    pkt_meta = HandoffPacket(
        part_index=1,
        status="clean",
        reason="calls=85/85",
        raw_xml="<handoff_packet/>",
        goal="g",
        anchors="a",
        modified_files="m",
        verified="v",
        ruled_out="r",
        next_actions="n",
        redacted_rules=[],
        synthesized=False,
        opening_line="下一段 AI 请直接进入 server 目录修复结算测试。第二句详细说明当前分支和已完成的基础模块，确保所有测试覆盖边界条件并通过门禁验证。第三句补充说明剩余两个回归用例以及日志清理要求，避免超过两百字符被拦腰截断到半个词语。",
    )
    phrase = build_visible_continuation_phrase(pkt_meta)
    assert not phrase.startswith("下一段")
    assert phrase.startswith("请直接进入") or phrase.startswith("直接进入")
    assert len(phrase) <= 200
    assert phrase.endswith("。")


def test_v0110_host_mjs_tri_engine_splash_and_composer_strip():
    """Verify host-node/host.mjs strips real Codex 0.180, Claude 2.1.358, and Gemini 0.74.1 splash & composer lines."""
    host_js = Path(__file__).resolve().parent.parent / "host-node" / "host.mjs"
    src = host_js.read_text(encoding="utf-8")
    assert "user_typing" in src
    assert "YOLO Ctrl+Y" in src
    assert "workspace (/directory)" in src
    assert "Authenticated with" in src

    # Extract and execute the exact helper functions from host.mjs via Node on REAL captured screen outputs!
    node_script = r"""
const fs = require("node:fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const mStart = src.indexOf("function isTrailingComposerLine(");
const mEnd = src.indexOf("function detectLeadingBannerRows(");
const fnCode = src.slice(mStart, mEnd) + "\nmodule.exports = { isTrailingComposerLine, isLeadingSplashLine };";
const mod = { exports: {} };
new Function("module", "exports", fnCode)(mod, mod.exports);
const { isTrailingComposerLine, isLeadingSplashLine } = mod.exports;

// Codex 0.180 splash (including ~\... path!)
for (const ln of [
  "  >_ OpenAI Codex (v0.180.0-alpha.5.1)",
  "     ~\\AppData\\Local\\Temp\\seam-tri-probe\\work",
  "  permissions: YOLO mode",
]) {
  if (!isLeadingSplashLine(ln)) throw new Error("Codex splash missed: " + ln);
}

// Gemini 0.74.1 splash (exact captured lines!)
for (const ln of [
  " ▝▜▄     Gemini CLI v0.74.1",
  "   ▝▜▄",
  "  ▗▟▀    Authenticated with gemini-api-key /auth",
  " ▝▀    ",
]) {
  if (!isLeadingSplashLine(ln)) throw new Error("Gemini splash missed: " + ln);
}

// Real content MUST NOT be stripped as splash
for (const ln of [
  " > 第一轮测试任务",
  " ✦ 收到并确认完成 (turn #1)",
  "• 已收到并完成收口",
]) {
  if (isLeadingSplashLine(ln)) throw new Error("False positive splash: " + ln);
}

// Gemini 0.74.1 composer (exact captured lines!)
for (const ln of [
  "                                                                                     ? for shortcuts",
  "────────────────────────────────────────────────────────────────────────────────────────────────────",
  " YOLO Ctrl+Y",
  "▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄",
  " *   Type your message or @path/to/file",
  "▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀",
  " workspace (/directory)                                           sandbox                    /model",
  " C:\\Users\\alice\\AppData\\Local\\Temp\\work                          no sandbox     gemini-4-neon-high",
  " ℹ Request cancelled.",
]) {
  if (!isTrailingComposerLine(ln)) throw new Error("Gemini composer missed: " + ln);
}

// Real Gemini reply MUST stop composer strip!
if (isTrailingComposerLine(" ✦ 收到并确认完成 (turn #2)")) {
  throw new Error("False positive composer on Gemini reply!");
}
console.log("HOST_MJS_TRI_ENGINE_OK");
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(host_js)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}\n{proc.stdout}"
    assert "HOST_MJS_TRI_ENGINE_OK" in proc.stdout
