"""Offline E2E & unit tests for seam v0.1.15 across ALL THREE engines (Codex + Claude Code + Gemini CLI):
1. `parse_cooldown_resume_ts` accurately parses Pirten's exact 403 Beijing suspension wording (both halfwidth/fullwidth parens, midnight wraparound, WS 400 wrapper, and relative Retry-After).
2. ANY upstream error (`last_status_code >= 400`, e.g. HTTP 403 on `N01` at 45 calls) strictly FREEZES the 45s lightweight closing confirmation so seam NEVER sends "已收到交付物" right after a 403!
3. When a temporary cooldown (`停到 HH:MM`) expires, seam auto-resumes cleanly in-place (with `user_typing` cancel and max-3 retry cap), and pauses closing-handoff timeouts during cooldown!
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time
from pathlib import Path

from seam.config import HandoffThresholds
from seam.isolation import SeamCredentials
from seam.metrics import parse_cooldown_resume_ts
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor
import seam.workspace_host as wh_mod

_BJ_TZ = timezone(timedelta(hours=8))


def test_v0115_parse_pirten_403_beijing_cooldown_and_midnight_wrap():
    # Exact Claude screenshot wording (halfwidth parens)
    now_bj = datetime(2026, 12, 29, 2, 11, 30, tzinfo=_BJ_TZ).timestamp()
    msg_cc = "API Error: 403 OpenAI 判定你刚才的一条请求有安全风险，你的账号先停到 02:21 (北京时间)，到点自动恢复，不影响其他任务。"
    parsed = parse_cooldown_resume_ts(403, msg_cc, now_ts=now_bj, base_buffer_secs=15.0)
    assert parsed is not None
    ts, label = parsed
    assert label == "02:21"
    expected = datetime(2026, 12, 29, 2, 21, 15, tzinfo=_BJ_TZ).timestamp()
    assert abs(ts - expected) < 1.0

    # Exact Codex screenshot wording (fullwidth parens + newline)
    msg_cx = "unexpected status 403 Forbidden: OpenAI 判定你刚才的一条请求有安全风险，你的账号先停到\n02:21（北京时间），到点自动恢复，不影响其他人。"
    parsed_cx = parse_cooldown_resume_ts(403, msg_cx, now_ts=now_bj, base_buffer_secs=15.0)
    assert parsed_cx is not None and parsed_cx[1] == "02:21"

    # Codex WS wrapped error (`status_code=400` carrying 403 suspension text)
    parsed_ws = parse_cooldown_resume_ts(400, msg_cx, now_ts=now_bj, base_buffer_secs=15.0)
    assert parsed_ws is not None and parsed_ws[1] == "02:21"

    # Midnight wraparound: 23:55 -> `停到 00:05` (next day!)
    now_late = datetime(2026, 12, 28, 23, 55, 0, tzinfo=_BJ_TZ).timestamp()
    parsed_mid = parse_cooldown_resume_ts(403, "账号先停到 00:05（北京时间），到点自动恢复", now_ts=now_late, base_buffer_secs=15.0)
    assert parsed_mid is not None
    assert parsed_mid[1] == "00:05"
    expected_mid = datetime(2026, 12, 29, 0, 5, 15, tzinfo=_BJ_TZ).timestamp()
    assert abs(parsed_mid[0] - expected_mid) < 1.0

    # Relative Retry-After on 429
    parsed_429 = parse_cooldown_resume_ts(429, "Rate limit exceeded. Retry-After 120 seconds.", now_ts=now_bj, base_buffer_secs=15.0)
    assert parsed_429 is not None
    assert abs((parsed_429[0] - now_bj) - 135.0) < 1.0


def test_v0115_http_403_freezes_auto_close_and_auto_resumes_after_cooldown_across_all_three_engines(tmp_path: Path):
    """Exact regression for N01 45-call 403 misfire: NEVER sends closing confirmation after 403, and auto-resumes when cooldown expires!"""
    old_jitter = wh_mod._COOLDOWN_JITTER_MAX_SECS
    wh_mod._COOLDOWN_JITTER_MAX_SECS = 0.0
    try:
        async def _run():
            for engine in ("codex", "claude", "gemini"):
                seam_home = tmp_path / f".seam_cd_{engine}"
                sup = WorkspaceSupervisor(
                    cwd=tmp_path,
                    seam_home=seam_home,
                    initial_engine=engine,  # type: ignore[arg-type]
                    thresholds=HandoffThresholds(soft_calls=85, soft_tokens=215_000),
                    max_auto_rollovers=200,
                    initial_goal_enabled=True,
                    initial_pinned_goal="N01 语义感知",
                )
                sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
                sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]
                sup.part_user_turns = 1
                sup.guard_two_turns = True

                sent_cmds: list[dict] = []
                resume_ev = asyncio.Event()

                async def _fake_send(cmd: dict) -> None:
                    sent_cmds.append(cmd)
                    if cmd.get("type") == "submit_pty_prompt":
                        resume_ev.set()

                sup._send_cmd = _fake_send  # type: ignore[method-assign]

                # Step 1: 45 calls done, then HTTP 403 hits (WITHOUT cooldown time first -> generic 403/500)
                sup.proxy.telemetry.api_calls = 45
                sup.proxy.telemetry.in_flight = 0
                sup.proxy.telemetry.last_response_has_tool_call = False
                sup.proxy.telemetry.last_status_code = 403
                sup.proxy.telemetry.last_activity_ts = time.time() - 60.0

                ticker = asyncio.create_task(sup._hud_ticker())
                try:
                    await asyncio.sleep(0.9)
                    # MUST NOT fire lightweight closing confirmation after HTTP 403!
                    assert not any(c.get("type") == "submit_pty_prompt" for c in sent_cmds), (
                        f"{engine}: misfired auto-close after HTTP 403!"
                    )

                    # Step 2: Receive Pirten 403 with cooldown timestamp -> shows countdown, does NOT misfire early
                    sup._on_proxy_error(
                        403,
                        "OpenAI 判定你刚才的一条请求有安全风险，你的账号先停到 23:59（北京时间），到点自动恢复",
                        None,
                    )
                    # Force cooldown to expire in 0.8s to test live auto-resume cleanly
                    sup._cooldown_resume_at = time.time() + 0.8
                    sup._cooldown_label = "02:21"
                    await asyncio.sleep(0.35)
                    assert "冷却中(至02:21)" in sup.notice
                    assert not any(c.get("type") == "submit_pty_prompt" for c in sent_cmds)

                    # Step 3: Cooldown expires -> auto-resumes cleanly with resume prompt (NOT closing confirmation!)
                    await asyncio.wait_for(resume_ev.wait(), timeout=3.0)
                    submits = [c for c in sent_cmds if c.get("type") == "submit_pty_prompt"]
                    assert len(submits) == 1
                    assert "已恢复" in submits[0]["text"]
                    assert "交付物与验收结果" not in submits[0]["text"]
                    assert sup._cooldown_retries_on_part == 1
                finally:
                    ticker.cancel()
                    try:
                        await ticker
                    except asyncio.CancelledError:
                        pass

        asyncio.run(_run())
    finally:
        wh_mod._COOLDOWN_JITTER_MAX_SECS = old_jitter


def test_v0115_user_typing_cancels_cooldown_auto_resume(tmp_path: Path):
    """If user types manually during cooldown countdown, scheduled auto-resume is cancelled cleanly."""

    async def _run():
        seam_home = tmp_path / ".seam_cd_cancel"
        sup = WorkspaceSupervisor(cwd=tmp_path, seam_home=seam_home, initial_engine="claude")
        sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
        sup.store = SessionStore(cwd=tmp_path, engine="claude", seam_home=seam_home, lazy=False)
        sup._cooldown_resume_at = time.time() + 120.0
        sup._cooldown_label = "02:21"
        sup.notice = "冷却中(至02:21)，02:00后自动续跑(输入取消)"

        await sup._dispatch_ui_event({"type": "user_typing"})
        assert sup._cooldown_resume_at == 0.0
        assert sup.notice == ""

    asyncio.run(_run())
