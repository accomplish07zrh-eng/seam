"""Offline E2E tests for seam v0.1.13 across ALL THREE engines (Codex + Claude Code + OpenCode):
IRON LAW: NEVER abort an in-flight upstream HTTP/SSE/WS response (`in_flight > 0`)!
1. Closing handoff turn taking > 75s (e.g. 150s thinking on 235K tokens) with `in_flight == 1` MUST NOT time out or kill the PTY!
2. Hard watermark (`hard_calls`/`hard_ctx`) & Emergency ceiling (`no_extra_call`) while `in_flight == 1` MUST NOT send Esc mid-stream;
   instead they queue `_pending_safe_stop` and fire IMMEDIATELY via `_on_proxy_telemetry` the millisecond `in_flight` drops to `0`!
3. If closing prompt truly fails to trigger any upstream call (`in_flight == 0` for >= 45s), safe fallback rollover proceeds cleanly.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from seam.config import HandoffThresholds
from seam.isolation import SeamCredentials
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor


def test_v0113_closing_turn_never_times_out_at_75s_while_in_flight_across_all_three_engines(tmp_path: Path):
    """Exact regression for the 19:08 84-call `助手的回复中途结束了` bug: 150s in-flight closing turn MUST NOT be killed!"""

    async def _run():
        for engine in ("codex", "claude", "gemini"):
            seam_home = tmp_path / f".seam_inflight_{engine}"
            sup = WorkspaceSupervisor(
                cwd=tmp_path,
                seam_home=seam_home,
                initial_engine=engine,  # type: ignore[arg-type]
                thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
                max_auto_rollovers=5,
            )
            sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
            sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]

            rollovers: list[str] = []
            rollover_ev = asyncio.Event()

            async def _fake_send(cmd: dict) -> None:
                pass

            async def _fake_rollover(**kwargs) -> None:
                rollovers.append(str(kwargs.get("reason") or ""))
                rollover_ev.set()

            sup._send_cmd = _fake_send  # type: ignore[method-assign]
            sup._rollover_native_part = _fake_rollover  # type: ignore[method-assign]

            # Simulate closing handoff turn sent 150 seconds ago (well past old 75s limit!), STILL streaming (`in_flight == 1`),
            # AND even at 245K tokens (`hit_no_extra`!) -> MUST NOT kill PTY while in_flight == 1!
            now = time.time()
            sup._second_turn_sent = True
            sup._second_turn_baseline_calls = 84
            sup._second_turn_sent_at = now - 150.0
            sup._second_turn_saw_busy = True
            sup._closing_handoff_reason = "hard_ctx=235K/235K"
            sup._closing_handoff_is_auto = True

            sup.proxy.telemetry.api_calls = 84
            sup.proxy.telemetry.last_input_tokens = 245_000
            sup.proxy.telemetry.in_flight = 1
            sup.proxy.telemetry.last_activity_ts = now - 5.0

            ticker = asyncio.create_task(sup._hud_ticker())
            try:
                await asyncio.sleep(1.1)
                assert rollovers == [], f"{engine}: MUST NOT kill live in-flight closing turn at 150s!"
                assert "绝不中途断流" in sup.notice

                # Now Call #85 completes cleanly (`in_flight -> 0`, `api_calls -> 85`, settles idle) -> rolls over cleanly!
                sup.proxy.telemetry.in_flight = 0
                sup.proxy.telemetry.api_calls = 85
                sup.proxy.telemetry.last_response_has_tool_call = False
                sup.proxy.telemetry.last_input_tokens = 180_000
                sup.proxy.telemetry.last_activity_ts = time.time()
                await asyncio.sleep(1.1)
                assert rollovers == [], f"{engine}: the finished card must settle before the Part is closed"
                sup.proxy.telemetry.last_activity_ts = time.time() - 5.0
                await asyncio.wait_for(rollover_ev.wait(), timeout=3.0)
                assert len(rollovers) == 1
            finally:
                ticker.cancel()
                try:
                    await ticker
                except asyncio.CancelledError:
                    pass

    asyncio.run(_run())


def test_v0113_hard_watermark_waits_for_in_flight_zero_then_intercepts_immediately_via_telemetry(tmp_path: Path):
    """Exact regression for `dcd6` P2: hitting hard_calls while `in_flight == 1` MUST NOT send Esc mid-stream; fires as soon as `in_flight` drops to `0`!"""

    async def _run():
        for engine in ("codex", "claude", "gemini"):
            seam_home = tmp_path / f".seam_hardwait_{engine}"
            sup = WorkspaceSupervisor(
                cwd=tmp_path,
                seam_home=seam_home,
                initial_engine=engine,  # type: ignore[arg-type]
                thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),  # hard_calls=93
                max_auto_rollovers=5,
            )
            sup.proxy = SeamLoopbackProxy(
                SeamCredentials(api_key="sk-test"),
                dlp_guard=True,
                on_telemetry=sup._on_proxy_telemetry,
            )
            sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]

            sent_cmds: list[dict] = []
            esc_ev = asyncio.Event()
            submit_ev = asyncio.Event()

            async def _fake_send(cmd: dict) -> None:
                sent_cmds.append(cmd)
                if cmd.get("type") == "send_pty_input" and cmd.get("text") == "\x1b":
                    esc_ev.set()
                elif cmd.get("type") == "submit_pty_prompt":
                    submit_ev.set()

            sup._send_cmd = _fake_send  # type: ignore[method-assign]

            # Call #93 finished a fast tool and Call #94 is ALREADY in flight (`in_flight == 1`)!
            sup.proxy.telemetry.api_calls = 93
            sup.proxy.telemetry.in_flight = 1
            sup.proxy.telemetry.last_response_has_tool_call = True
            sup.proxy.telemetry.last_activity_ts = time.time()

            ticker = asyncio.create_task(sup._hud_ticker())
            try:
                await asyncio.sleep(0.9)
                # MUST NOT have sent Esc or submit while in_flight == 1!
                assert not any(c.get("type") == "send_pty_input" for c in sent_cmds), f"{engine}: aborted in-flight call!"
                assert not any(c.get("type") == "submit_pty_prompt" for c in sent_cmds)
                assert sup._pending_safe_stop is not None

                # The instant Call #94 completes cleanly (`in_flight -> 0`), `_on_proxy_telemetry` intercepts IMMEDIATELY!
                sup.proxy.telemetry.api_calls = 94
                sup.proxy.telemetry.in_flight = 0
                sup.proxy.telemetry.last_response_has_tool_call = True
                sup.proxy._emit_telemetry()

                await asyncio.wait_for(esc_ev.wait(), timeout=2.0)
                await asyncio.wait_for(submit_ev.wait(), timeout=5.0)
                assert sup._second_turn_sent is True
            finally:
                ticker.cancel()
                try:
                    await ticker
                except asyncio.CancelledError:
                    pass

    asyncio.run(_run())


def test_v0113_closing_turn_with_no_start_falls_back_after_45s_when_in_flight_zero(tmp_path: Path):
    """If closing prompt genuinely fails to submit (`in_flight == 0` for >= 45s), safe fallback rollover triggers cleanly."""

    async def _run():
        seam_home = tmp_path / ".seam_nostart"
        sup = WorkspaceSupervisor(cwd=tmp_path, seam_home=seam_home, initial_engine="claude")
        sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup.store = SessionStore(cwd=tmp_path, engine="claude", seam_home=seam_home, lazy=False)

        rollover_ev = asyncio.Event()

        async def _fake_send(cmd: dict) -> None:
            pass

        async def _fake_rollover(**kwargs) -> None:
            rollover_ev.set()

        sup._send_cmd = _fake_send  # type: ignore[method-assign]
        sup._rollover_native_part = _fake_rollover  # type: ignore[method-assign]

        sup._second_turn_sent = True
        sup._second_turn_baseline_calls = 86
        sup._second_turn_sent_at = time.time() - 50.0
        sup._second_turn_saw_busy = False
        sup.proxy.telemetry.api_calls = 86
        sup.proxy.telemetry.in_flight = 0

        ticker = asyncio.create_task(sup._hud_ticker())
        try:
            await asyncio.wait_for(rollover_ev.wait(), timeout=3.0)
        finally:
            ticker.cancel()
            try:
                await ticker
            except asyncio.CancelledError:
                pass

    asyncio.run(_run())
