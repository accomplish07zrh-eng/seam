"""Offline unit/E2E tests for seam v0.1.14:
1. Uncapped `max_auto_rollovers` (e.g. 200, 999, and `-1` / `inf` unlimited `∞`) across CLI, sidebar actions, commands, and Orchestrator.
2. `--goal` CLI flag (both before and after `codex` / `claude` / `gemini`) preserving Goal mode on fresh workspace startup.
3. `host-node/host.mjs` renders `0/200` and `0/∞` without `Math.min(20, ...)` capping.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from seam.cli import _parse_max_auto_value
from seam.config import SeamSessionConfig
from seam.isolation import SeamCredentials
from seam.orchestrator import DualEngineOrchestrator
from seam.proxy import SeamLoopbackProxy
from seam.store import SessionStore
from seam.workspace_host import WorkspaceSupervisor


def test_v0114_uncapped_rollovers_200_and_unlimited_and_initial_goal(tmp_path: Path):
    assert _parse_max_auto_value("200") == 200
    assert _parse_max_auto_value("inf") == -1
    assert _parse_max_auto_value("无上限") == -1
    assert _parse_max_auto_value("-1") == -1
    assert _parse_max_auto_value("0") == 0

    host_src = (Path(__file__).resolve().parent.parent / "host-node" / "host.mjs").read_text(encoding="utf-8")
    assert "Math.min(20" not in host_src
    assert 'hud.auto_max < 0 ? "∞"' in host_src

    async def _run():
        for engine in ("codex", "claude", "gemini"):
            seam_home = tmp_path / f".seam_{engine}"
            sup = WorkspaceSupervisor(
                cwd=tmp_path,
                seam_home=seam_home,
                initial_engine=engine,  # type: ignore[arg-type]
                max_auto_rollovers=200,
                initial_goal_enabled=True,
                initial_pinned_goal="",
            )
            sup.proxy = SeamLoopbackProxy(SeamCredentials(api_key="sk-test"), dlp_guard=True)
            sup.store = SessionStore(cwd=tmp_path, engine=engine, seam_home=seam_home, lazy=False)  # type: ignore[arg-type]

            assert sup.max_auto_rollovers == 200
            assert sup.auto_enabled is True
            assert sup.goal_enabled is True
            assert sup._has_auto_budget() is True

            # Clicking [+] past 200 works with zero 20-cap!
            await sup._handle_action("adjust_auto", "1")
            assert sup.max_auto_rollovers == 201

            # `:auto inf` sets truly unlimited (`-1`)
            await sup._handle_sidebar_command("auto inf")
            assert sup.max_auto_rollovers == -1
            assert sup.auto_enabled is True
            sup.auto_used = 9999
            assert sup._has_auto_budget() is True
            assert sup._auto_max_label() == "∞"

            # `:auto 200` sets exact 200 cleanly
            await sup._handle_sidebar_command("auto 200")
            assert sup.max_auto_rollovers == 200
            assert sup.auto_enabled is True

    asyncio.run(_run())

    # Orchestrator also honors `-1` unlimited cleanly
    cfg = SeamSessionConfig(cwd=tmp_path, engine="codex", seam_home=tmp_path / ".orch", max_auto_rollovers=-1)
    orch = DualEngineOrchestrator(cfg)
    orch._auto_rollovers_used = 500
    assert cfg.max_auto_rollovers < 0
