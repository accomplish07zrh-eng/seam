"""Offline E2E tests for seam v0.1.12 across ALL THREE engines (Codex 0.180 + Claude 2.1.358 + OpenCode):
1. Source prevention: soft-idle watermark (85..92 calls) lets AI reply `<task_complete>true</task_complete>` to stay
   cleanly in the current Part instead of spawning a pointless 3-call Part N+1!
2. `< 15` calls silence across ANY Part (Part 1, Part 2, Part 3):
   - When ANY Part stops with `< 15` assistant calls (`api_calls < 15`), seam sends ZERO automatic prompts
     (no closing confirmation, no audit padding, never locks the session), leaving it cleanly open so the user
     can keep assigning follow-up tasks in the same session to cross 15 calls naturally!
   - Once the session reaches `>= 15` calls and sits idle 45s+ with `user_turns < 2`, lightweight closing confirmation fires cleanly!
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from seam.config import HandoffThresholds
from seam.handoff import (
    build_closing_handoff_prompt,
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
            root = seam_home / f"{engine}_home"

            if engine == "claude":
                jdir = seam_home / "claude_home" / "projects" / "D--dev"
                jdir.mkdir(parents=True)
                jpath = jdir / f"{sid}.jsonl"
                def _write_history(done: bool) -> None:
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
                def _write_history(done: bool) -> None:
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
                root = seam_home / "opencode_home" / sid / "1"
                path = root / "data/opencode/opencode.db"
                path.parent.mkdir(parents=True)
                with closing(sqlite3.connect(path)) as db:
                    db.executescript("""
                        CREATE TABLE session(id, parent_id, directory);
                        CREATE TABLE message(id, session_id, time_created, data);
                        CREATE TABLE part(id, session_id, message_id, time_created, data);
                    """)
                    db.execute("INSERT INTO session VALUES(?, NULL, ?)", (sid, str(tmp_path)))
                    db.commit()

                def _write_history(done: bool) -> None:
                    n = 3 if done else 1
                    answer = "<task_complete>true</task_complete> 已交付" if done else "已完成全部任务"
                    with closing(sqlite3.connect(path)) as db:
                        for i, role, text in ((n, "user", "软水位确认" if done else "主任务"), (n+1, "assistant", answer)):
                            msg = dict(role=role, finish="stop", time=dict(completed=i))
                            db.execute("INSERT INTO message VALUES(?,?,?,?)", (i, sid, i, json.dumps(msg)))
                            part = json.dumps(dict(type="text", text=text))
                            db.execute("INSERT INTO part VALUES(?,?,?,?,?)", (i, sid, i, i, part))
                        db.commit()

            _write_history(done=False)

            sup = WorkspaceSupervisor(
                cwd=tmp_path,
                seam_home=seam_home,
                initial_engine=engine,  # type: ignore[arg-type]
                thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
                max_auto_rollovers=5,
            )
            sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
            sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]
            sup._engine_home = root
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
                _write_history(done=True)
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


def test_v0112_any_part_below_15_calls_never_auto_prompts_across_all_three_engines(tmp_path: Path):
    """For ANY Part (Part 1 or Part 2) stopping at `< 15` calls (e.g. 3 or 14 calls), seam sends ZERO auto prompts and leaves session unlocked."""

    async def _run():
        for engine in ("codex", "claude", "gemini"):
            for part_idx, calls in ((1, 3), (2, 3), (1, 14), (2, 14)):
                seam_home = tmp_path / f".seam_lt15_{engine}_p{part_idx}_{calls}"
                sup = WorkspaceSupervisor(
                    cwd=tmp_path,
                    seam_home=seam_home,
                    initial_engine=engine,  # type: ignore[arg-type]
                    thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
                )
                sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
                sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]
                sup.part_index = part_idx
                sup.part_user_turns = 1
                sup.guard_two_turns = True
                sup.auto_enabled = True

                sent_cmds: list[dict] = []

                async def _fake_send(cmd: dict) -> None:
                    sent_cmds.append(cmd)

                sup._send_cmd = _fake_send  # type: ignore[method-assign]
                sup.proxy.telemetry.api_calls = calls
                sup.proxy.telemetry.in_flight = 0
                sup.proxy.telemetry.last_response_has_tool_call = False
                sup.proxy.telemetry.last_activity_ts = time.time() - 90.0

                ticker = asyncio.create_task(sup._hud_ticker())
                try:
                    await asyncio.sleep(0.8)
                    assert not any(c.get("type") == "submit_pty_prompt" for c in sent_cmds), (
                        f"{engine} P{part_idx} ({calls} calls < 15) MUST NOT send any auto prompt!"
                    )
                    assert sup._part_confirmed_complete is False
                    assert sup._early_verify_turn_sent is False
                    assert sup.notice == ""
                finally:
                    ticker.cancel()
                    try:
                        await ticker
                    except asyncio.CancelledError:
                        pass

    asyncio.run(_run())
