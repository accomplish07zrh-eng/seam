"""Offline E2E tests for both Codex & Claude Code engines: auto-rollover, 400 recovery, lineage, and store."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from seam.config import HandoffThresholds, SeamSessionConfig
from seam.handoff import parse_native_jsonl_entries
from seam.orchestrator import DualEngineOrchestrator, OrchestratorHooks
from seam.store import delete_session_globally, find_session_globally, list_all_sessions

MOCK_CODEX = Path(__file__).parent / "mock_codex_server.py"
MOCK_CLAUDE = Path(__file__).parent / "mock_claude_cli.py"


def test_e2e_codex_rollover_dlp_recovery_and_lineage(tmp_path: Path):
    async def _run():
        rollovers: list[tuple[int, int, str]] = []
        cfg = SeamSessionConfig(
            cwd=tmp_path,
            engine="codex",
            seam_home=tmp_path / ".seam",
            thresholds=HandoffThresholds(idle_prerotate_calls=3, soft_calls=5, hard_calls=8, no_extra_call_calls=10),
            codex_cmd=[sys.executable, "-u", str(MOCK_CODEX)],
        )
        orch = DualEngineOrchestrator(
            cfg,
            hooks=OrchestratorHooks(on_rollover=lambda a, b, r: rollovers.append((a, b, r))),
        )
        await orch.start()
        try:
            # 1. Soft watermark auto-rollover Part 1 -> Part 2
            res = await orch.send_user_message("完成功能 [STEPS=10]")
            assert res["part_index"] == 2
            assert "CODEX_DONE" in res["final_text"]
            assert "has_handoff=True" in res["final_text"]
            assert "dev_guard=True" in res["final_text"]
            assert rollovers and rollovers[0][:2] == (1, 2)

            # 2. Pirten HTTP 400 auth-header block -> auto transcript export + clean Part 3 recovery!
            res2 = await orch.send_user_message("排查鉴权 [DLP_400] [STEPS=3]")
            assert res2["part_index"] == 3
            assert "CODEX_DONE" in res2["final_text"]
            assert "has_handoff=True" in res2["final_text"]

            lineage = orch.store.get_lineage()
            assert len(lineage["parts"]) == 3
            assert lineage["parts"][1]["transcript"] is not None
        finally:
            await orch.close()

        # Verify global lookup by suffix + delete
        all_s = list_all_sessions(tmp_path / ".seam", engine="codex", include_legacy=False)
        assert len(all_s) == 1
        sid = all_s[0]["session_id"]
        hit, req_p = find_session_globally(f"{sid[-4:]}@2", seam_home=tmp_path / ".seam", include_legacy=False)
        assert hit is not None and hit["session_id"] == sid and req_p == 2
        delete_session_globally(sid, seam_home=tmp_path / ".seam")
        assert list_all_sessions(tmp_path / ".seam", engine="codex", include_legacy=False) == []

    asyncio.run(_run())


def test_e2e_claude_code_stream_json_rollover_and_400_recovery(tmp_path: Path):
    async def _run():
        rollovers: list[tuple[int, int, str]] = []
        cfg = SeamSessionConfig(
            cwd=tmp_path,
            engine="claude",
            seam_home=tmp_path / ".seam",
            thresholds=HandoffThresholds(idle_prerotate_calls=3, soft_calls=5, hard_calls=8, no_extra_call_calls=10),
            claude_cmd=[sys.executable, "-u", str(MOCK_CLAUDE)],
        )
        orch = DualEngineOrchestrator(
            cfg,
            hooks=OrchestratorHooks(on_rollover=lambda a, b, r: rollovers.append((a, b, r))),
        )
        await orch.start()
        try:
            # 1. Claude Code soft watermark rollover Part 1 -> Part 2
            res = await orch.send_user_message("重构路由 [STEPS=10]")
            assert res["engine"] == "claude"
            assert res["part_index"] == 2
            assert "CLAUDE_DONE" in res["final_text"]
            assert "has_handoff=True" in res["final_text"]
            assert rollovers and rollovers[0][:2] == (1, 2)

            # 2. Pirten HTTP 400 no-compact block -> clean Part 3 recovery!
            res2 = await orch.send_user_message("继续跑单测 [COMPACT_400] [STEPS=3]")
            assert res2["part_index"] == 3
            assert "CLAUDE_DONE" in res2["final_text"]
            assert "has_handoff=True" in res2["final_text"]
        finally:
            await orch.close()

        all_cc = list_all_sessions(tmp_path / ".seam", engine="claude", include_legacy=False)
        assert len(all_cc) == 1
        assert all_cc[0]["parts_count"] == 3

    asyncio.run(_run())


def test_native_jsonl_parsers_for_both_engines(tmp_path: Path):
    codex_jsonl = tmp_path / "rollout.jsonl"
    codex_jsonl.write_text(
        '{"type":"session_meta","payload":{"id":"thr_native_1"}}\n'
        '{"type":"event_msg","payload":{"type":"user_message","message":"检查路由"}}\n'
        '{"type":"event_msg","payload":{"type":"agent_message","message":"已定位 auth.ts:42"}}\n',
        encoding="utf-8",
    )
    sid1, entries1 = parse_native_jsonl_entries("codex", codex_jsonl)
    assert sid1 == "thr_native_1"
    assert len(entries1) == 2

    claude_jsonl = tmp_path / "claude.jsonl"
    claude_jsonl.write_text(
        '{"type":"user","sessionId":"cc_native_9","message":{"content":"修复数据库池"}}\n'
        '{"type":"assistant","sessionId":"cc_native_9","message":{"content":[{"type":"text","text":"已修复 pool.ts"}]}}\n',
        encoding="utf-8",
    )
    sid2, entries2 = parse_native_jsonl_entries("claude", claude_jsonl)
    assert sid2 == "cc_native_9"
    assert len(entries2) == 2
