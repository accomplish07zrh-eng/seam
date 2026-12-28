"""Offline E2E tests for seam v0.1.8:
Automatic 2nd-turn regression/acceptance prompt when an autonomous 1-turn Part finishes early (<85 calls) and goes idle.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from seam.config import HandoffThresholds
from seam.handoff import build_auto_verify_second_turn_prompt
from seam.isolation import SeamCredentials
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor


def test_v018_early_idle_one_turn_session_auto_dispatches_concrete_verification_turn_once(tmp_path: Path):
    """If a 1-turn Part finishes early (< soft_calls) and idles 12s+, seam auto-sends ONE grounded verification 2nd turn (no rollover, no spam)."""

    async def _run():
        # Verify single-line prompt formatting & concrete file grounding
        p_txt = build_auto_verify_second_turn_prompt(
            touched_files=["D:/tmp/wt-t01/server/src/mahjong.ts", "D:/tmp/wt-t01/godot/mahjong.gd"],
            pinned_goal="麻将 2.0 番型算番",
            need_more_steps=True,
        )
        assert "\n" not in p_txt and "\r" not in p_txt
        assert "mahjong.ts" in p_txt and "mahjong.gd" in p_txt
        assert "麻将 2.0" in p_txt

        seam_home = tmp_path / ".seam"
        claude_proj = seam_home / "claude_home" / "projects" / "D--dev"
        claude_proj.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        jpath = claude_proj / f"{sid}.jsonl"
        jpath.write_text(
            "\n".join(
                [
                    json.dumps({"type": "user", "sessionId": sid, "message": {"role": "user", "content": "【T01】实现麻将 2.0"}}),
                    json.dumps(
                        {
                            "type": "assistant",
                            "sessionId": sid,
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "tool_use", "id": "tu1", "name": "Edit", "input": {"file_path": "server/src/mahjong.ts"}},
                                    {"type": "text", "text": "已实现麻将 2.0 基础逻辑"},
                                ],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        sup = WorkspaceSupervisor(
            cwd=tmp_path,
            seam_home=seam_home,
            initial_engine="claude",
            thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
            max_auto_rollovers=5,
        )
        sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup.store = SessionStore(cwd=tmp_path, engine="claude", seam_home=seam_home, lazy=False)
        sup._engine_home = seam_home / "claude_home"
        sup.native_thread_id = sid
        sup.part_user_turns = 1
        sup.guard_two_turns = True
        sup.auto_enabled = True

        sent_cmds: list[dict] = []
        rollovers: list[str] = []
        submitted_ev = asyncio.Event()

        async def _fake_send(cmd: dict) -> None:
            sent_cmds.append(cmd)
            if cmd.get("type") == "submit_pty_prompt":
                submitted_ev.set()

        async def _fake_rollover(**kwargs) -> None:
            rollovers.append(str(kwargs.get("reason") or ""))

        sup._send_cmd = _fake_send  # type: ignore[method-assign]
        sup._rollover_native_part = _fake_rollover  # type: ignore[method-assign]

        # Simulate finishing early at 24 calls (< 85) and sitting idle for 50 seconds with only 1 user turn!
        sup.proxy.telemetry.api_calls = 24
        sup.proxy.telemetry.last_input_tokens = 80_000
        sup.proxy.telemetry.in_flight = 0
        sup.proxy.telemetry.last_response_has_tool_call = False
        sup.proxy.telemetry.last_activity_ts = time.time() - 50.0

        ticker = asyncio.create_task(sup._hud_ticker())
        try:
            await asyncio.wait_for(submitted_ev.wait(), timeout=3.0)
            submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
            assert len(submits) == 1
            assert "mahjong.ts" in submits[0]["text"]
            assert "无需再调用工具" in submits[0]["text"]
            assert "git status" not in submits[0]["text"]
            assert sup._early_verify_turn_sent is True
            assert sup._part_confirmed_complete is True
            # Must NOT trigger a Part rollover!
            assert rollovers == []

            # Even if it idles again later, must NOT spam a 2nd auto-close prompt!
            sup.proxy.telemetry.last_activity_ts = time.time() - 60.0
            await asyncio.sleep(1.1)
            assert len([c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]) == 1
        finally:
            ticker.cancel()
            try:
                await ticker
            except asyncio.CancelledError:
                pass

        # Verify: when auto_enabled=False and api_calls=15 (>= 15 floor), guard_two_turns STILL sends lightweight closing confirmation!
        sup3 = WorkspaceSupervisor(cwd=tmp_path, seam_home=seam_home, initial_engine="claude")
        sup3.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup3.store = SessionStore(cwd=tmp_path, engine="claude", seam_home=seam_home, lazy=False)
        sup3.part_user_turns = 1
        sup3.guard_two_turns = True
        sup3.auto_enabled = False
        cmds3: list[dict] = []
        ev3 = asyncio.Event()

        async def _fake_send3(cmd: dict) -> None:
            cmds3.append(cmd)
            if cmd.get("type") == "submit_pty_prompt":
                ev3.set()

        sup3._send_cmd = _fake_send3  # type: ignore[method-assign]
        sup3.proxy.telemetry.api_calls = 15
        sup3.proxy.telemetry.in_flight = 0
        sup3.proxy.telemetry.last_response_has_tool_call = False
        sup3.proxy.telemetry.last_activity_ts = time.time() - 50.0

        ticker3 = asyncio.create_task(sup3._hud_ticker())
        try:
            await asyncio.wait_for(ev3.wait(), timeout=3.0)
            assert any(
                c.get("type") == "submit_pty_prompt"
                and "交付物与验收结果" in c.get("text", "")
                and "无需再调用工具" in c.get("text", "")
                for c in cmds3
            )
            assert sup3._part_confirmed_complete is True
        finally:
            ticker3.cancel()
            try:
                await ticker3
            except asyncio.CancelledError:
                pass

        # Verify: if session ALREADY has 2 real user turns, early-idle auto-close MUST NOT fire!
        sup2 = WorkspaceSupervisor(cwd=tmp_path, seam_home=seam_home, initial_engine="claude")
        sup2.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup2.store = SessionStore(cwd=tmp_path, engine="claude", seam_home=seam_home, lazy=False)
        sup2.part_user_turns = 2
        cmds2: list[dict] = []

        async def _fake_send2(cmd: dict) -> None:
            cmds2.append(cmd)

        sup2._send_cmd = _fake_send2  # type: ignore[method-assign]
        sup2.proxy.telemetry.api_calls = 24
        sup2.proxy.telemetry.in_flight = 0
        sup2.proxy.telemetry.last_response_has_tool_call = False
        sup2.proxy.telemetry.last_activity_ts = time.time() - 60.0

        ticker2 = asyncio.create_task(sup2._hud_ticker())
        try:
            await asyncio.sleep(1.1)
            assert not any(c.get("type") == "submit_pty_prompt" for c in cmds2)
        finally:
            ticker2.cancel()
            try:
                await ticker2
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())
