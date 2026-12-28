"""Offline E2E tests for seam v0.1.11 across ALL THREE engines (Codex 0.180 + Claude 2.1.358 + Gemini 0.74.1):
1. Source prevention: soft-idle watermark (85..92 calls) lets AI reply `<task_complete>true</task_complete>` to stay
   cleanly in the current Part instead of spawning a pointless 3-call Part N+1!
2. Two-zone early-idle quality guard:
   - Zone A (`api_calls >= 15`): lightweight closing confirmation (forbids tool calls/edits, locks out rollover).
   - Zone B (`1 <= api_calls < 15`, e.g. rollover Part 2 stopping at 3 calls!): sends bounded step-by-step audit
     (proportional step target, max 2 attempts hard cap) so Part 2 reliably crosses >= 15 calls without scope creep!
   - Countdown notice differentiates `< 15` vs `>= 15` and cancels immediately on `user_typing`.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from seam.config import HandoffThresholds
from seam.handoff import (
    build_closing_handoff_prompt,
    build_short_part_audit_prompt,
    has_task_complete_signal,
)
from seam.isolation import SeamCredentials
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor


def test_v0111_soft_idle_task_complete_cancels_unnecessary_rollover_across_all_three_engines(tmp_path: Path):
    """When Part 1 naturally finishes at 86 calls (soft-idle), AI replying `<task_complete>true</task_complete>` stays in Part 1 with ZERO Part 2 spawned."""
    assert has_task_complete_signal("<task_complete>true</task_complete>\n已全部完成。") is True
    assert has_task_complete_signal("<task_complete>true</task_complete><handoff_packet><goal>x</goal></handoff_packet>") is False
    p_allow = build_closing_handoff_prompt("calls=86/85", allow_complete_without_rollover=True)
    assert "<task_complete>true</task_complete>" in p_allow
    assert "\n" not in p_allow

    async def _run():
        for engine in ("codex", "claude", "gemini"):
            seam_home = tmp_path / f".seam_complete_{engine}"
            sid = f"11111111-2222-3333-4444-{engine.ljust(12, '0')[:12]}"

            if engine == "claude":
                jdir = seam_home / "claude_home" / "projects" / "D--dev"
                jdir.mkdir(parents=True)
                jpath = jdir / f"{sid}.jsonl"
                def _write_jsonl(done: bool) -> None:
                    lines = [
                        json.dumps({"type": "user", "sessionId": sid, "message": {"role": "user", "content": "主任务"}}),
                        json.dumps({"type": "assistant", "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "已完成全部任务"}]}}),
                    ]
                    if done:
                        lines.append(json.dumps({"type": "user", "sessionId": sid, "message": {"role": "user", "content": "软水位确认"}}))
                        lines.append(json.dumps({"type": "assistant", "sessionId": sid, "message": {"role": "assistant", "content": [{"type": "text", "text": "<task_complete>true</task_complete> 本阶段已全部交付收口。"}]}}))
                    jpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
            elif engine == "codex":
                jdir = seam_home / "codex_home" / "sessions" / "2026" / "12" / "28"
                jdir.mkdir(parents=True)
                jpath = jdir / f"rollout-2026-12-28T16-00-00-{sid}.jsonl"
                def _write_jsonl(done: bool) -> None:
                    lines = [
                        json.dumps({"type": "session_meta", "payload": {"id": sid}}),
                        json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "主任务"}]}}),
                        json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "已完成全部任务"}}),
                    ]
                    if done:
                        lines.append(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "软水位确认"}]}}))
                        lines.append(json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "<task_complete>true</task_complete> 本阶段已全部交付收口。"}}))
                    jpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
            else:
                jdir = seam_home / "gemini_home" / ".gemini" / "tmp" / "work" / "chats"
                jdir.mkdir(parents=True)
                jpath = jdir / f"session-2026-12-28T16-00-{sid[:8]}.jsonl"
                def _write_jsonl(done: bool) -> None:
                    lines = [
                        json.dumps({"sessionId": sid, "kind": "main"}),
                        json.dumps({"id": "u1", "type": "user", "content": [{"text": "主任务"}]}),
                        json.dumps({"id": "a1", "type": "gemini", "content": "已完成全部任务"}),
                    ]
                    if done:
                        lines.append(json.dumps({"id": "u2", "type": "user", "content": [{"text": "软水位确认"}]}))
                        lines.append(json.dumps({"id": "a2", "type": "gemini", "content": "<task_complete>true</task_complete> 本阶段已全部交付收口。"}))
                    jpath.write_text("\n".join(lines) + "\n", encoding="utf-8")

            _write_jsonl(done=False)

            sup = WorkspaceSupervisor(
                cwd=tmp_path,
                seam_home=seam_home,
                initial_engine=engine,  # type: ignore[arg-type]
                thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
                max_auto_rollovers=5,
            )
            sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
            sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]
            sup._engine_home = seam_home / f"{engine}_home"
            sup.native_thread_id = sid
            sup.part_index = 1
            sup.part_user_turns = 1

            sent_cmds: list[dict] = []
            rollovers: list[str] = []
            prompt_ev = asyncio.Event()

            async def _fake_send(cmd: dict) -> None:
                sent_cmds.append(cmd)
                if cmd.get("type") == "submit_pty_prompt":
                    prompt_ev.set()

            async def _fake_rollover(**kwargs) -> None:
                rollovers.append(str(kwargs.get("reason") or ""))

            sup._send_cmd = _fake_send  # type: ignore[method-assign]
            sup._rollover_native_part = _fake_rollover  # type: ignore[method-assign]

            # Part 1 sits idle at 86 calls (>= soft_calls=85, < hard_calls=93)
            sup.proxy.telemetry.api_calls = 86
            sup.proxy.telemetry.in_flight = 0
            sup.proxy.telemetry.last_response_has_tool_call = False
            sup.proxy.telemetry.last_activity_ts = time.time() - 5.0

            ticker = asyncio.create_task(sup._hud_ticker())
            try:
                await asyncio.wait_for(prompt_ev.wait(), timeout=3.0)
                submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
                assert len(submits) == 1
                assert "<task_complete>true</task_complete>" in submits[0]["text"]
                assert sup._closing_allow_complete is True

                # AI replies `<task_complete>true</task_complete>` in 1 call (86 -> 87) and settles idle!
                _write_jsonl(done=True)
                sup.proxy.telemetry.api_calls = 87
                sup.proxy.telemetry.in_flight = 0
                sup.proxy.telemetry.last_response_has_tool_call = False
                sup.proxy.telemetry.last_activity_ts = time.time() - 5.0

                await asyncio.sleep(1.3)
                assert rollovers == [], f"{engine}: must NOT spawn Part 2 when AI confirms task_complete!"
                assert sup._part_confirmed_complete is True
                assert sup._second_turn_sent is False
                assert "免切废段" in sup.notice
                # Even later at 87 calls idle, ZERO further prompts or rollovers!
                sup.proxy.telemetry.last_activity_ts = time.time() - 60.0
                await asyncio.sleep(1.0)
                assert rollovers == []
                assert len([c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]) == 1
            finally:
                ticker.cancel()
                try:
                    await ticker
                except asyncio.CancelledError:
                    pass

    asyncio.run(_run())


def test_v0111_short_rollover_part_two_below_15_calls_gets_bounded_audit_capped_at_2_attempts(tmp_path: Path):
    """If rollover Part 2 wraps up in only 3 calls (< 15), seam runs bounded step-by-step audit (max 2 attempts) across all 3 engines, and stops cleanly once >= 15."""
    p1 = build_short_part_audit_prompt(
        touched_files=["D:/dev/server/src/match.ts"],
        pinned_goal="收尾联调",
        current_calls=3,
        target_calls=16,
        attempt=1,
    )
    p2 = build_short_part_audit_prompt(
        touched_files=["D:/dev/server/src/match.ts"],
        pinned_goal="收尾联调",
        current_calls=9,
        target_calls=16,
        attempt=2,
    )
    assert "\n" not in p1 and "\n" not in p2
    assert "match.ts" in p1 and "严禁新开需求或大重构" in p1
    assert "15~21 步" in p1
    assert "9~15 步" in p2

    async def _run():
        for engine in ("codex", "claude", "gemini"):
            seam_home = tmp_path / f".seam_short_{engine}"
            sup = WorkspaceSupervisor(
                cwd=tmp_path,
                seam_home=seam_home,
                initial_engine=engine,  # type: ignore[arg-type]
                thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
            )
            sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
            sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]
            sup.part_index = 2  # Rollover Part 2!
            sup.part_user_turns = 1
            sup.guard_two_turns = True

            sent_cmds: list[dict] = []
            ev1 = asyncio.Event()
            ev2 = asyncio.Event()

            async def _fake_send(cmd: dict) -> None:
                sent_cmds.append(cmd)
                if cmd.get("type") == "submit_pty_prompt":
                    submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
                    if len(submits) == 1:
                        ev1.set()
                    elif len(submits) == 2:
                        ev2.set()

            sup._send_cmd = _fake_send  # type: ignore[method-assign]

            # Step 1: Part 2 finishes in 3 calls (< 15), 35s idle -> countdown warning shown, NOT submitted yet!
            sup.proxy.telemetry.api_calls = 3
            sup.proxy.telemetry.in_flight = 0
            sup.proxy.telemetry.last_response_has_tool_call = False
            sup.proxy.telemetry.last_activity_ts = time.time() - 35.0

            ticker = asyncio.create_task(sup._hud_ticker())
            try:
                await asyncio.sleep(0.7)
                assert sup.notice.startswith("本段仅3轮(<15)，")
                assert not ev1.is_set()

                # Step 2: Reaches 46s idle -> Attempt 1 bounded audit fires!
                sup.proxy.telemetry.last_activity_ts = time.time() - 46.0
                await asyncio.wait_for(ev1.wait(), timeout=3.0)
                submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
                assert len(submits) == 1
                assert "交付前分步质量审计" in submits[0]["text"]
                assert sup._short_part_audit_attempts == 1

                # Step 3: Suppose AI only ran 6 calls (now 9 calls, STILL < 15!) and idles 46s again -> Attempt 2 fires!
                sup.part_user_turns = 2
                sup.proxy.telemetry.api_calls = 9
                sup.proxy.telemetry.last_activity_ts = time.time() - 46.0
                await asyncio.wait_for(ev2.wait(), timeout=3.0)
                submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
                assert len(submits) == 2
                assert "只读复核" in submits[1]["text"]
                assert sup._short_part_audit_attempts == 2

                # Step 4: Hard cap at 2 attempts — even if still < 15 and idle 60s, MUST NEVER spam Attempt 3!
                sup.part_user_turns = 3
                sup.proxy.telemetry.api_calls = 12
                sup.proxy.telemetry.last_activity_ts = time.time() - 60.0
                await asyncio.sleep(1.1)
                assert len([c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]) == 2
            finally:
                ticker.cancel()
                try:
                    await ticker
                except asyncio.CancelledError:
                    pass

    asyncio.run(_run())
